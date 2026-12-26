"""Verificador externo único e fail-closed de 5 gates (`src/ff_jobs/verify.py`)."""

from __future__ import annotations

import difflib
import hashlib
import json
import re
import shutil
import subprocess
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Final
from urllib.parse import urlparse

import pymupdf

from ff_jobs.render import render_cv_tex, section_titles_for_language
from ff_jobs.schemas import (
    MAX_EXPERIENCE_BULLETS,
    MAX_PROJECT_SUMMARY_CHARS,
    MAX_SUMMARY_CHARS,
    MAX_SUMMARY_LINES,
    MIN_EXPERIENCE_BULLETS,
    MIN_SUMMARY_CHARS,
    CVData,
    EvidenceGraph,
    is_english_proficiency_term,
    normalize_term,
)
from ff_jobs.template_spec import (
    DEFAULT_TEMPLATE_RELPATH,
    extract_preamble_and_body,
    inspect_template,
)

DEFAULT_BASELINE_PATH: Final[Path] = Path("data/baseline.json")
MARGIN_TOLERANCE_PT: Final[float] = 4.5

# Hook de compatibilidade TeX Live 2023 para o par `provide=*` + `\babelprovide[import]{portuguese}`
# do template original sem modificar um único byte do arquivo `.tex`.
_BABEL_TL2023_PRETEX: Final[str] = (
    r"\AddToHook{package/babel/after}{"
    r"\expandafter\let\csname portuguesedate\endcsname\relax"
    r"\expandafter\let\csname portuguesedate \endcsname\relax}"
)

# Vocabulário técnico para varredura fail-closed de termos no corpo `.tex` e no texto do PDF.
# Inclui tecnologias com grafia inequívoca (evitando palavras comuns da língua como 'go' minúsculo).
_SCAN_TECH_PATTERNS: Final[tuple[tuple[str, re.Pattern[str]], ...]] = tuple(
    (
        canonical,
        re.compile(pattern, flags=flags),
    )
    for canonical, pattern, flags in (
        ("Python", r"\bPython\b", re.IGNORECASE),
        ("TypeScript", r"\bTypeScript\b", re.IGNORECASE),
        ("JavaScript", r"\bJavaScript\b", re.IGNORECASE),
        ("Golang", r"\bGolang\b", re.IGNORECASE),
        ("Go", r"\bGo\b", 0),
        ("Rust", r"\bRust\b", re.IGNORECASE),
        ("Java", r"\bJava\b", re.IGNORECASE),
        ("Kotlin", r"\bKotlin\b", re.IGNORECASE),
        ("Swift", r"\bSwift\b", re.IGNORECASE),
        ("C++", r"(?<![A-Za-z0-9])C\+\+(?![A-Za-z0-9])", 0),
        ("C#", r"(?<![A-Za-z0-9])C#(?![A-Za-z0-9])", 0),
        ("PHP", r"\bPHP\b", re.IGNORECASE),
        ("Ruby", r"\bRuby\b", re.IGNORECASE),
        ("Elixir", r"\bElixir\b", re.IGNORECASE),
        ("Scala", r"\bScala\b", re.IGNORECASE),
        ("SQL", r"\bSQL\b", 0),
        ("Bash", r"\bBash\b", re.IGNORECASE),
        ("FastAPI", r"\bFastAPI\b", re.IGNORECASE),
        ("Django", r"\bDjango\b", re.IGNORECASE),
        ("Flask", r"\bFlask\b", re.IGNORECASE),
        ("Pydantic", r"\bPydantic\b", re.IGNORECASE),
        ("SQLAlchemy", r"\bSQLAlchemy\b", re.IGNORECASE),
        ("httpx", r"\bhttpx\b", re.IGNORECASE),
        ("pytest", r"\bpytest\b", re.IGNORECASE),
        ("PyYAML", r"\bPyYAML\b", re.IGNORECASE),
        ("Jinja2", r"\bJinja2\b", re.IGNORECASE),
        ("Typer", r"\bTyper\b", re.IGNORECASE),
        ("PyMuPDF", r"\bPyMuPDF\b", re.IGNORECASE),
        ("React", r"\bReact\b", re.IGNORECASE),
        ("Next.js", r"\bNext\.?js\b", re.IGNORECASE),
        ("Vue", r"\bVue(?:\.js)?\b", re.IGNORECASE),
        ("Angular", r"\bAngular\b", re.IGNORECASE),
        ("Svelte", r"\bSvelte\b", re.IGNORECASE),
        ("Tailwind", r"\bTailwind(?:CSS)?\b", re.IGNORECASE),
        ("GraphQL", r"\bGraphQL\b", re.IGNORECASE),
        ("Node.js", r"\bNode\.?js\b", re.IGNORECASE),
        ("Flutter", r"\bFlutter\b", re.IGNORECASE),
        ("React Native", r"\bReact\s+Native\b", re.IGNORECASE),
        ("Spring Boot", r"\bSpring\s+Boot\b", re.IGNORECASE),
        ("AWS", r"\bAWS\b", 0),
        ("GCP", r"\bGCP\b", 0),
        ("Google Cloud", r"\bGoogle\s+Cloud\b", re.IGNORECASE),
        ("Azure", r"\bAzure\b", re.IGNORECASE),
        ("Kubernetes", r"\b(?:Kubernetes|K8s)\b", re.IGNORECASE),
        ("Docker", r"\bDocker\b", re.IGNORECASE),
        ("Terraform", r"\bTerraform\b", re.IGNORECASE),
        ("Ansible", r"\bAnsible\b", re.IGNORECASE),
        ("PostgreSQL", r"\bPostgre(?:s|SQL)\b", re.IGNORECASE),
        ("MySQL", r"\bMySQL\b", re.IGNORECASE),
        ("MongoDB", r"\bMongoDB\b", re.IGNORECASE),
        ("Redis", r"\bRedis\b", re.IGNORECASE),
        ("Kafka", r"\bKafka\b", re.IGNORECASE),
        ("RabbitMQ", r"\bRabbitMQ\b", re.IGNORECASE),
        ("Elasticsearch", r"\bElasticsearch\b", re.IGNORECASE),
        ("DynamoDB", r"\bDynamoDB\b", re.IGNORECASE),
        ("Spark", r"\bApache\s+Spark\b", re.IGNORECASE),
        ("Airflow", r"\bAirflow\b", re.IGNORECASE),
        ("Snowflake", r"\bSnowflake\b", re.IGNORECASE),
        ("BigQuery", r"\bBigQuery\b", re.IGNORECASE),
        ("Databricks", r"\bDatabricks\b", re.IGNORECASE),
        ("gRPC", r"\bgRPC\b", re.IGNORECASE),
        ("Prometheus", r"\bPrometheus\b", re.IGNORECASE),
        ("Grafana", r"\bGrafana\b", re.IGNORECASE),
        ("OpenTelemetry", r"\bOpenTelemetry\b", re.IGNORECASE),
        ("PyTorch", r"\bPyTorch\b", re.IGNORECASE),
        ("TensorFlow", r"\bTensorFlow\b", re.IGNORECASE),
        ("LangChain", r"\bLangChain\b", re.IGNORECASE),
        ("Playwright", r"\bPlaywright\b", re.IGNORECASE),
        ("Selenium", r"\bSelenium\b", re.IGNORECASE),
        ("WordPress", r"\bWordPress\b", re.IGNORECASE),
        ("Salesforce", r"\bSalesforce\b", re.IGNORECASE),
    )
)


@dataclass(frozen=True, slots=True)
class FontDescriptor:
    """Assinatura normalizada de fonte extraída via `pdffonts` (sem prefixo de subset)."""

    name: str
    font_type: str
    encoding: str
    emb: bool
    sub: bool
    uni: bool


@dataclass(frozen=True, slots=True)
class BaselineSpec:
    """Baseline visual, tipográfico e geométrico do template imutável."""

    template_sha256: str
    latex_engine: str
    fonts: tuple[FontDescriptor, ...]
    page_width_pt: float
    page_height_pt: float
    measured_margins_pt: dict[str, float]
    min_margins_pt: dict[str, float]
    content_bbox_pt: tuple[float, float, float, float]
    line_count: int

    def to_json_dict(self) -> dict[str, Any]:
        return {
            "template_sha256": self.template_sha256,
            "latex_engine": self.latex_engine,
            "pdffonts": [asdict(f) for f in self.fonts],
            "page_width_pt": self.page_width_pt,
            "page_height_pt": self.page_height_pt,
            "measured_margins_pt": self.measured_margins_pt,
            "min_margins_pt": self.min_margins_pt,
            "content_bbox_pt": list(self.content_bbox_pt),
            "line_count": self.line_count,
        }

    @classmethod
    def from_json_dict(cls, data: dict[str, Any]) -> BaselineSpec:
        fonts = tuple(FontDescriptor(**item) for item in data["pdffonts"])
        bbox_raw = data["content_bbox_pt"]
        return cls(
            template_sha256=str(data["template_sha256"]),
            latex_engine=str(data["latex_engine"]),
            fonts=fonts,
            page_width_pt=float(data["page_width_pt"]),
            page_height_pt=float(data["page_height_pt"]),
            measured_margins_pt={k: float(v) for k, v in data["measured_margins_pt"].items()},
            min_margins_pt={k: float(v) for k, v in data["min_margins_pt"].items()},
            content_bbox_pt=(
                float(bbox_raw[0]),
                float(bbox_raw[1]),
                float(bbox_raw[2]),
                float(bbox_raw[3]),
            ),
            line_count=int(data["line_count"]),
        )


@dataclass(frozen=True, slots=True)
class GateResult:
    """Resultado individual de um dos 5 gates fail-closed."""

    gate: int
    name: str
    passed: bool
    errors: tuple[str, ...] = ()
    details: dict[str, Any] | None = None


@dataclass(frozen=True, slots=True)
class VerificationReport:
    """Relatório consolidado e auditável dos 5 gates com hashes `sha256`."""

    passed: bool
    passed_gates: int
    total_gates: int
    sha256: dict[str, str | None]
    gates: tuple[GateResult, ...]
    llm_usage: dict[str, Any] | None = None

    def to_json_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "passed": self.passed,
            "passed_gates": self.passed_gates,
            "total_gates": self.total_gates,
            "sha256": self.sha256,
            "gates": [
                {
                    "gate": g.gate,
                    "name": g.name,
                    "passed": g.passed,
                    "errors": list(g.errors),
                    "details": g.details or {},
                }
                for g in self.gates
            ],
        }
        if self.llm_usage is not None:
            payload["llm_usage"] = self.llm_usage
        return payload

    @classmethod
    def from_json_dict(cls, data: Mapping[str, Any]) -> VerificationReport:
        """Desserializa relatórios novos ou legados (sem `llm_usage`) de forma retrocompatível."""
        raw_gates = data.get("gates", [])
        gates = tuple(
            GateResult(
                gate=int(g["gate"]),
                name=str(g["name"]),
                passed=bool(g["passed"]),
                errors=tuple(str(err) for err in g.get("errors", [])),
                details=dict(g["details"]) if isinstance(g.get("details"), Mapping) else None,
            )
            for g in raw_gates
            if isinstance(g, Mapping)
        )
        raw_sha = data.get("sha256", {})
        sha_map: dict[str, str | None] = (
            {str(k): (str(v) if v is not None else None) for k, v in raw_sha.items()}
            if isinstance(raw_sha, Mapping)
            else {}
        )
        raw_llm = data.get("llm_usage")
        llm_usage = dict(raw_llm) if isinstance(raw_llm, Mapping) else None
        return cls(
            passed=bool(data["passed"]),
            passed_gates=int(data["passed_gates"]),
            total_gates=int(data["total_gates"]),
            sha256=sha_map,
            gates=gates,
            llm_usage=llm_usage,
        )


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _parse_pdffonts(pdf_path: Path) -> tuple[FontDescriptor, ...]:
    proc = subprocess.run(
        ["pdffonts", str(pdf_path)],
        check=True,
        capture_output=True,
        text=True,
    )
    lines = proc.stdout.splitlines()
    descriptors: dict[str, FontDescriptor] = {}
    for line in lines[2:]:
        stripped = line.strip()
        if not stripped:
            continue
        # Colunas finais fixas de `pdffonts`: <encoding> <emb> <sub> <uni> <obj_num> <obj_gen>
        match = re.match(
            r"^(\S+)\s+(.+?)\s+(\S+)\s+(yes|no)\s+(yes|no)\s+(yes|no)\s+\d+\s+\d+$",
            stripped,
        )
        if not match:
            continue
        raw_name, font_type, encoding, emb, sub, uni = match.groups()
        clean_name = re.sub(r"^[A-Z]{6}\+", "", raw_name)
        descriptors[clean_name] = FontDescriptor(
            name=clean_name,
            font_type=font_type.strip(),
            encoding=encoding.strip(),
            emb=emb == "yes",
            sub=sub == "yes",
            uni=uni == "yes",
        )
    return tuple(descriptors[k] for k in sorted(descriptors))


def _compile_tex_in_dir(
    tex_file: Path,
    latex_engine_flag: str,
) -> tuple[int, str, str, Path, Path]:
    """Compila `tex_file` dentro de seu diretório (temporário) via `latexmk`."""
    cmd = [
        "latexmk",
        latex_engine_flag,
        "-interaction=nonstopmode",
        "-halt-on-error",
    ]
    if latex_engine_flag == "-lualatex":
        cmd.extend(["-usepretex", f"-pretex={_BABEL_TL2023_PRETEX}"])
    cmd.append(tex_file.name)

    proc = subprocess.run(
        cmd,
        cwd=tex_file.parent,
        check=False,
        capture_output=True,
        text=True,
    )
    pdf_file = tex_file.with_suffix(".pdf")
    log_file = tex_file.with_suffix(".log")
    return proc.returncode, proc.stdout, proc.stderr, pdf_file, log_file


def _extract_page_geometry(
    page: pymupdf.Page,
) -> tuple[dict[str, float], tuple[float, float, float, float], int]:
    page_dict = page.get_text("dict")
    line_rects: list[pymupdf.Rect] = []
    for block in page_dict.get("blocks", []):
        if block.get("type") != 0:
            continue
        for line in block.get("lines", []):
            text = "".join(span.get("text", "") for span in line.get("spans", [])).strip()
            if text:
                line_rects.append(pymupdf.Rect(line["bbox"]))

    if not line_rects:
        raise ValueError("Nenhum bloco textual encontrado na página do PDF.")

    min_x0 = min(r.x0 for r in line_rects)
    min_y0 = min(r.y0 for r in line_rects)
    max_x1 = max(r.x1 for r in line_rects)
    max_y1 = max(r.y1 for r in line_rects)

    margins = {
        "left": round(min_x0, 2),
        "top": round(min_y0, 2),
        "right": round(page.rect.width - max_x1, 2),
        "bottom": round(page.rect.height - max_y1, 2),
    }
    content_bbox = (round(min_x0, 2), round(min_y0, 2), round(max_x1, 2), round(max_y1, 2))
    return margins, content_bbox, len(line_rects)


def ensure_baseline(
    *,
    template_path: Path | str = DEFAULT_TEMPLATE_RELPATH,
    baseline_path: Path | str = DEFAULT_BASELINE_PATH,
    force: bool = False,
) -> BaselineSpec:
    """Compila o template uma única vez em diretório temporário e cacheia `data/baseline.json`."""
    resolved_template = Path(template_path).expanduser()
    inspection = inspect_template(resolved_template)
    resolved_baseline = Path(baseline_path).expanduser()

    if not force and resolved_baseline.is_file():
        try:
            cached = BaselineSpec.from_json_dict(
                json.loads(resolved_baseline.read_text(encoding="utf-8"))
            )
            if cached.template_sha256 == inspection.sha256:
                return cached
        except (OSError, ValueError, KeyError, TypeError):
            pass

    with tempfile.TemporaryDirectory(prefix="ff_jobs_baseline_") as tmp_dir:
        tmp_tex = Path(tmp_dir) / "baseline_template.tex"
        tmp_tex.write_bytes(resolved_template.read_bytes())
        rc, stdout, stderr, tmp_pdf, tmp_log = _compile_tex_in_dir(
            tmp_tex,
            inspection.latexmk_engine_flag,
        )
        if rc != 0 or not tmp_pdf.is_file():
            log_tail = (
                tmp_log.read_text(encoding="utf-8", errors="ignore")[-1500:]
                if tmp_log.is_file()
                else f"{stdout}\n{stderr}"[-1500:]
            )
            raise RuntimeError(
                f"Falha ao compilar baseline do template {resolved_template}: {log_tail}"
            )

        fonts = _parse_pdffonts(tmp_pdf)
        with pymupdf.open(tmp_pdf) as doc:
            if doc.page_count != 1:
                raise RuntimeError(
                    f"Template base gerou {doc.page_count} páginas (esperado exatamente 1)."
                )
            page = doc[0]
            page_width = round(page.rect.width, 2)
            page_height = round(page.rect.height, 2)
            measured_margins, content_bbox, line_count = _extract_page_geometry(page)

    # No template A4, top e bottom usam a mesma margem de geometry (0.95cm ≈ 26.93pt),
    # enquanto left e right usam 1.25cm (≈ 35.43pt; right medido considera overhang tipográfico).
    horiz_floor = round(min(measured_margins["left"], measured_margins["right"]), 2)
    vert_floor = round(min(measured_margins["top"], measured_margins["bottom"]), 2)
    min_margins = {
        "left": horiz_floor,
        "right": horiz_floor,
        "top": vert_floor,
        "bottom": vert_floor,
    }

    spec = BaselineSpec(
        template_sha256=inspection.sha256,
        latex_engine=inspection.latexmk_engine_flag,
        fonts=fonts,
        page_width_pt=page_width,
        page_height_pt=page_height,
        measured_margins_pt=measured_margins,
        min_margins_pt=min_margins,
        content_bbox_pt=content_bbox,
        line_count=line_count,
    )
    resolved_baseline.parent.mkdir(parents=True, exist_ok=True)
    resolved_baseline.write_text(
        json.dumps(spec.to_json_dict(), ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return spec


def _extract_skills_tokens_from_tex_body(tex_body: str, skills_title: str) -> list[str]:
    """Extrai os tokens listados na seção Habilidades/Skills diretamente do `.tex`."""
    escaped_heading = re.escape(rf"\cvsection{{{skills_title}}}")
    sec_match = re.search(
        rf"{escaped_heading}\s*\\begin\{{cvitemize\}}(.*?)\\end\{{cvitemize\}}",
        tex_body,
        flags=re.DOTALL,
    )
    if not sec_match:
        return []

    block = sec_match.group(1)
    tokens: list[str] = []
    for raw_line in block.splitlines():
        line = raw_line.strip()
        if not line.startswith(r"\item "):
            continue
        item_body = line.removeprefix(r"\item ").strip()
        for piece in item_body.split(r"\cvsep"):
            cleaned = piece.strip()
            bold_match = re.fullmatch(r"\\textbf\{(.*)\}", cleaned)
            if bold_match:
                cleaned = bold_match.group(1).strip()
            # Reverte escapes LaTeX comuns para comparação contra o grafo
            unescaped = (
                cleaned.replace(r"\#", "#")
                .replace(r"\&", "&")
                .replace(r"\_", "_")
                .replace(r"\%", "%")
                .replace(r"\$", "$")
            )
            if unescaped:
                tokens.append(unescaped)
    return tokens


def _scan_ungrounded_tech_terms(text: str, graph: EvidenceGraph) -> list[str]:
    ungrounded: list[str] = []
    seen: set[str] = set()
    for canonical, pattern in _SCAN_TECH_PATTERNS:
        if pattern.search(text) and not graph.has_term(canonical):
            if canonical not in seen:
                seen.add(canonical)
                ungrounded.append(canonical)
    return ungrounded


def _run_gate_1_grounding(
    cv_data: CVData,
    graph: EvidenceGraph,
    tex_source: str,
    pdf_text: str,
    required_skills: Sequence[str] = (),
) -> GateResult:
    errors: list[str] = []

    # 1. Comprimento do Professional Summary (400-600 chars, parágrafo único)
    summary_text = cv_data.summary.strip()
    if "\n" in summary_text or "\r" in summary_text:
        errors.append("O Professional Summary deve ser um parágrafo único sem quebras de linha.")
    if len(summary_text) < MIN_SUMMARY_CHARS or len(summary_text) > MAX_SUMMARY_CHARS:
        errors.append(
            f"O Professional Summary deve ter entre {MIN_SUMMARY_CHARS} e {MAX_SUMMARY_CHARS} "
            f"caracteres (atual={len(summary_text)})."
        )

    # 2. Quantidade de bullets por experiência profissional (2 a 5 bullets)
    for exp in cv_data.experiences:
        bullet_count = len(exp.bullets)
        if bullet_count < MIN_EXPERIENCE_BULLETS or bullet_count > MAX_EXPERIENCE_BULLETS:
            errors.append(
                f"Experiência {exp.company!r} ({exp.role!r}) deve ter entre "
                f"{MIN_EXPERIENCE_BULLETS} e {MAX_EXPERIENCE_BULLETS} bullets "
                f"(atual={bullet_count})."
            )

    # 3. Comprimento estrito das descrições de projeto (<= 150 chars, linha única) e URL GitHub
    repo_urls_lower = {name.lower(): url for name, url in graph.repos_urls.items()}
    for proj in cv_data.projects:
        if "\n" in proj.summary or "\r" in proj.summary:
            errors.append(f"Projeto {proj.name!r} contém quebra de linha no resumo.")
        if len(proj.summary) > MAX_PROJECT_SUMMARY_CHARS:
            errors.append(
                f"Projeto {proj.name!r} excede {MAX_PROJECT_SUMMARY_CHARS} caracteres "
                f"(len={len(proj.summary)})."
            )
        ev_proj = graph.get_by_id(proj.evidence_ref)
        expected_repo_url: str | None = None
        if ev_proj is not None and ev_proj.repo and ev_proj.repo.lower() in repo_urls_lower:
            expected_repo_url = repo_urls_lower[ev_proj.repo.lower()]
        elif proj.name.strip().lower() in repo_urls_lower:
            expected_repo_url = repo_urls_lower[proj.name.strip().lower()]
        if expected_repo_url and proj.url.strip() != expected_repo_url:
            errors.append(
                f"Projeto {proj.name!r} deve incluir a URL do repositório "
                f"{expected_repo_url!r} (atual={proj.url!r})."
            )

    # 4. Resolução de todos os evidence_ref e consistência das skills
    for ref in cv_data.all_evidence_refs():
        if not graph.has_id(ref):
            errors.append(f"evidence_ref inexistente no grafo: {ref!r}")

    cv_skill_norms: set[str] = set()
    for category in cv_data.skills:
        for skill in category.items:
            cv_skill_norms.add(normalize_term(skill.name))
            if not graph.has_term(skill.name):
                errors.append(f"Skill {skill.name!r} ausente no grafo de evidências.")
            ev = graph.get_by_id(skill.evidence_ref)
            if ev is not None and not graph.find_by_term(skill.name):
                errors.append(
                    f"Skill {skill.name!r} não corresponde ao termo da evidência {ev.id!r}."
                )

    # Skills obrigatórias com sinergia direta na vaga devem constar na seção Skills
    for req_skill in required_skills:
        req_norm = normalize_term(req_skill)
        if req_norm and graph.has_term(req_skill) and req_norm not in cv_skill_norms:
            errors.append(
                f"Skill verificada com sinergia à vaga ausente na seção Skills: {req_skill!r}"
            )

    # Quando o grafo declara nível de proficiência em inglês, exige exibição em Skills
    english_ev = next(
        (item for item in graph.items if is_english_proficiency_term(item.term)),
        None,
    )
    if english_ev is not None:
        english_norm = normalize_term(english_ev.term)
        if english_norm not in cv_skill_norms:
            errors.append(
                "Nível de proficiência em inglês declarado no grafo "
                f"({english_ev.term!r}) ausente na seção Skills."
            )

    # 5. Extração direta do corpo `.tex` e do texto do PDF para barrar termos fora do grafo
    _, tex_body = extract_preamble_and_body(tex_source)
    titles = section_titles_for_language(cv_data.language)
    tex_skill_tokens = _extract_skills_tokens_from_tex_body(tex_body, titles["skills"])
    for token in tex_skill_tokens:
        if not graph.has_term(token):
            errors.append(f"Termo na seção Habilidades do .tex fora do grafo: {token!r}")

    for ungrounded in _scan_ungrounded_tech_terms(tex_body, graph):
        errors.append(f"Termo técnico no .tex sem evidência no grafo: {ungrounded!r}")

    if pdf_text:
        for ungrounded in _scan_ungrounded_tech_terms(pdf_text, graph):
            msg = f"Termo técnico no PDF sem evidência no grafo: {ungrounded!r}"
            if msg not in errors:
                errors.append(msg)

    return GateResult(
        gate=1,
        name="Grounding & Comprimento",
        passed=len(errors) == 0,
        errors=tuple(errors),
        details={
            "summary_chars": len(summary_text),
            "checked_evidence_refs": len(cv_data.all_evidence_refs()),
            "projects_checked": len(cv_data.projects),
            "tex_skills_checked": len(tex_skill_tokens),
        },
    )


def _run_gate_2_determinism_and_template(
    cv_data: CVData,
    tex_path: Path,
    template_path: Path,
    baseline: BaselineSpec,
) -> GateResult:
    errors: list[str] = []
    template_bytes = template_path.read_bytes()
    current_template_sha = _sha256_bytes(template_bytes)
    if current_template_sha != baseline.template_sha256:
        errors.append(
            f"SHA-256 de {template_path} diverge do baseline "
            f"({current_template_sha} != {baseline.template_sha256})."
        )

    disk_tex_bytes = tex_path.read_bytes()
    disk_tex_str = disk_tex_bytes.decode("utf-8")
    template_str = template_bytes.decode("utf-8")

    try:
        cv_preamble, _ = extract_preamble_and_body(disk_tex_str)
        tpl_preamble, _ = extract_preamble_and_body(template_str)
    except ValueError as exc:
        return GateResult(
            gate=2,
            name="Determinismo & Template",
            passed=False,
            errors=(str(exc),),
        )

    diff_lines = list(
        difflib.unified_diff(
            tpl_preamble.splitlines(keepends=True),
            cv_preamble.splitlines(keepends=True),
            fromfile=str(template_path),
            tofile=str(tex_path),
        )
    )
    if diff_lines:
        preview = "".join(diff_lines[:12]).strip()
        errors.append(f"Preâmbulo de {tex_path.name} diverge do template base:\n{preview}")

    rerendered_bytes = render_cv_tex(cv_data, template_path=template_path).encode("utf-8")
    if rerendered_bytes != disk_tex_bytes:
        errors.append(
            f"Saída de render_cv_tex em memória difere byte a byte de {tex_path.name}."
        )

    return GateResult(
        gate=2,
        name="Determinismo & Template",
        passed=len(errors) == 0,
        errors=tuple(errors),
        details={
            "template_sha256": current_template_sha,
            "preamble_diff_lines": len(diff_lines),
            "byte_exact_match": rerendered_bytes == disk_tex_bytes,
        },
    )


def _parse_pdfinfo_pages(pdf_path: Path) -> int:
    proc = subprocess.run(
        ["pdfinfo", str(pdf_path)],
        check=True,
        capture_output=True,
        text=True,
    )
    for line in proc.stdout.splitlines():
        if line.startswith("Pages:"):
            return int(line.split(":", 1)[1].strip())
    raise ValueError("Campo 'Pages:' não encontrado na saída de pdfinfo.")


def _run_gate_3_compilation_and_typography(
    tex_path: Path,
    baseline: BaselineSpec,
    work_dir: Path,
) -> tuple[GateResult, Path | None]:
    errors: list[str] = []
    tmp_tex = work_dir / "cv_verify.tex"
    tmp_tex.write_bytes(tex_path.read_bytes())

    rc, stdout, stderr, tmp_pdf, tmp_log = _compile_tex_in_dir(tmp_tex, baseline.latex_engine)
    log_text = (
        tmp_log.read_text(encoding="utf-8", errors="ignore")
        if tmp_log.is_file()
        else f"{stdout}\n{stderr}"
    )

    if rc != 0 or not tmp_pdf.is_file():
        errors.append(f"Compilação latexmk ({baseline.latex_engine}) falhou com código {rc}.")
        tail = "\n".join(log_text.splitlines()[-15:])
        if tail:
            errors.append(f"Trecho final do log:\n{tail}")
        return (
            GateResult(
                gate=3,
                name="Compilação & Tipografia",
                passed=False,
                errors=tuple(errors),
                details={"exit_code": rc},
            ),
            None,
        )

    overfull_matches = re.findall(r"Overfull \\[hv]box[^\n]*", log_text)
    if overfull_matches:
        for match in overfull_matches[:5]:
            errors.append(f"Aviso tipográfico proibido no .log: {match}")

    pdfinfo_pages = _parse_pdfinfo_pages(tmp_pdf)
    with pymupdf.open(tmp_pdf) as doc:
        fitz_pages = doc.page_count

    if pdfinfo_pages != 1 or fitz_pages != 1:
        errors.append(
            f"O PDF compilado deve ter exatamente 1 página "
            f"(pdfinfo={pdfinfo_pages}, pymupdf={fitz_pages})."
        )

    return (
        GateResult(
            gate=3,
            name="Compilação & Tipografia",
            passed=len(errors) == 0,
            errors=tuple(errors),
            details={
                "exit_code": rc,
                "pages_pdfinfo": pdfinfo_pages,
                "pages_pymupdf": fitz_pages,
                "overfull_count": len(overfull_matches),
            },
        ),
        tmp_pdf,
    )


def _count_summary_lines_in_pdf(page: pymupdf.Page, language: str) -> int | None:
    """Conta as linhas visuais renderizadas do bloco Professional Summary no PDF."""
    titles = section_titles_for_language(language)
    summary_title = titles["summary"]
    skills_title = titles["skills"]

    raw_lines: list[tuple[float, float, str]] = []
    text_dict = page.get_text("dict")
    for block in text_dict.get("blocks", []):
        if block.get("type") != 0:
            continue
        for line in block.get("lines", []):
            spans = line.get("spans", [])
            line_text = "".join(str(sp.get("text") or "") for sp in spans).strip()
            if not line_text:
                continue
            bbox = line.get("bbox", (0.0, 0.0, 0.0, 0.0))
            raw_lines.append((float(bbox[1]), float(bbox[3]), line_text))

    raw_lines.sort(key=lambda item: item[0])
    summary_y1: float | None = None
    skills_y0: float | None = None
    for y0, y1, text in raw_lines:
        if summary_y1 is None and text == summary_title:
            summary_y1 = y1
            continue
        if summary_y1 is not None and text == skills_title:
            skills_y0 = y0
            break

    if summary_y1 is None or skills_y0 is None:
        return None

    distinct_y: list[float] = []
    for y0, y1, _text in raw_lines:
        mid_y = (y0 + y1) / 2.0
        if summary_y1 < mid_y < skills_y0:
            if not distinct_y or abs(y0 - distinct_y[-1]) > 2.0:
                distinct_y.append(y0)
    return len(distinct_y)


def _run_gate_4_geometry_and_links(
    pdf_path: Path,
    baseline: BaselineSpec,
    cv_data: CVData,
) -> tuple[GateResult, str]:
    errors: list[str] = []
    with pymupdf.open(pdf_path) as doc:
        if doc.page_count < 1:
            return (
                GateResult(
                    gate=4,
                    name="Geometria & Links",
                    passed=False,
                    errors=("PDF sem páginas.",),
                ),
                "",
            )
        page = doc[0]
        pdf_text = page.get_text("text")

        if abs(page.rect.width - baseline.page_width_pt) > 1.0 or (
            abs(page.rect.height - baseline.page_height_pt) > 1.0
        ):
            errors.append(
                f"Dimensões da página ({page.rect.width:.2f}x{page.rect.height:.2f}) divergem "
                f"do baseline ({baseline.page_width_pt:.2f}x{baseline.page_height_pt:.2f})."
            )

        margins, content_bbox, line_count = _extract_page_geometry(page)
        for side in ("left", "right", "top", "bottom"):
            min_allowed = baseline.min_margins_pt[side] - MARGIN_TOLERANCE_PT
            if margins[side] < min_allowed:
                errors.append(
                    f"Margem '{side}' ({margins[side]:.2f}pt) violou o limite mínimo do baseline "
                    f"({min_allowed:.2f}pt)."
                )

        # Colisão de bounding boxes no nível de palavras
        words = page.get_text("words")
        word_rects = [
            (pymupdf.Rect(w[0], w[1], w[2], w[3]), str(w[4]))
            for w in words
            if str(w[4]).strip()
        ]
        collisions = 0
        for idx in range(len(word_rects)):
            r1, t1 = word_rects[idx]
            for jdx in range(idx + 1, len(word_rects)):
                r2, t2 = word_rects[jdx]
                inter = r1 & r2
                if not inter.is_empty and inter.width > 1.5 and inter.height > 2.0:
                    collisions += 1
                    if collisions <= 3:
                        errors.append(
                            f"Colisão de bounding box entre {t1!r} e {t2!r} "
                            f"(interseção {inter.width:.1f}x{inter.height:.1f}pt)."
                        )

        # Validação de anotações de hyperlink (URIs)
        links = page.get_links()
        for link in links:
            uri = str(link.get("uri") or "").strip()
            rect = link.get("from")
            if not uri:
                errors.append("Anotação de hyperlink sem URI encontrada no PDF.")
                continue
            if any(ch.isspace() for ch in uri):
                errors.append(f"URI de hyperlink contém espaços inválidos: {uri!r}")
                continue
            parsed = urlparse(uri)
            if parsed.scheme.lower() not in {"https", "http", "mailto"}:
                errors.append(f"Esquema inválido em URI de hyperlink no PDF: {uri!r}")
            elif parsed.scheme.lower() in {"https", "http"} and not parsed.netloc:
                errors.append(f"Host ausente em URI de hyperlink no PDF: {uri!r}")
            elif parsed.scheme.lower() == "mailto" and not parsed.path:
                errors.append(f"Destinatário ausente em URI mailto no PDF: {uri!r}")

            if isinstance(rect, pymupdf.Rect) and (rect.is_empty or rect.width <= 0):
                errors.append(f"Retângulo geométrico inválido para hyperlink {uri!r}.")

        summary_lines = _count_summary_lines_in_pdf(page, cv_data.language)
        if summary_lines is not None and summary_lines > MAX_SUMMARY_LINES:
            errors.append(
                f"O Professional Summary renderizou {summary_lines} linhas no PDF "
                f"(máximo permitido: {MAX_SUMMARY_LINES})."
            )

    return (
        GateResult(
            gate=4,
            name="Geometria & Links",
            passed=len(errors) == 0,
            errors=tuple(errors),
            details={
                "margins_pt": margins,
                "content_bbox_pt": list(content_bbox),
                "line_count": line_count,
                "summary_lines": summary_lines,
                "bbox_collisions": collisions,
                "hyperlinks_checked": len(links),
            },
        ),
        pdf_text,
    )


def _run_pdftotext(pdf_path: Path, mode_flag: str) -> str:
    proc = subprocess.run(
        ["pdftotext", mode_flag, str(pdf_path), "-"],
        check=True,
        capture_output=True,
        text=True,
    )
    return proc.stdout


def _run_gate_5_visual_and_ats(
    pdf_path: Path,
    cv_data: CVData,
    baseline: BaselineSpec,
) -> GateResult:
    errors: list[str] = []
    cv_fonts = _parse_pdffonts(pdf_path)
    baseline_by_name = {f.name: f for f in baseline.fonts}

    if not cv_fonts:
        errors.append("Nenhuma fonte detectada por pdffonts no PDF final.")

    for font in cv_fonts:
        if not font.emb or not font.uni:
            errors.append(
                f"Fonte {font.name!r} sem embedding completo ou mapa Unicode "
                f"(emb={font.emb}, uni={font.uni})."
            )
        base_font = baseline_by_name.get(font.name)
        if base_font is None:
            errors.append(f"Fonte {font.name!r} não pertence ao baseline do template.")
        elif (font.font_type, font.encoding) != (base_font.font_type, base_font.encoding):
            errors.append(
                f"Assinatura da fonte {font.name!r} ({font.font_type}/{font.encoding}) "
                f"diverge do baseline ({base_font.font_type}/{base_font.encoding})."
            )

    cv_font_names = {f.name for f in cv_fonts}
    required_faces = {"NotoSans-Regular", "NotoSans-Bold"}
    if cv_data.experiences:
        required_faces = {f.name for f in baseline.fonts}
    missing_faces = sorted(required_faces - cv_font_names)
    if missing_faces:
        errors.append(f"Fontes do baseline ausentes no PDF gerado: {missing_faces!r}")

    raw_text = _run_pdftotext(pdf_path, "-raw")
    layout_text = _run_pdftotext(pdf_path, "-layout")

    for label, extracted in (("pdftotext -raw", raw_text), ("pdftotext -layout", layout_text)):
        if not extracted.strip():
            errors.append(f"Extração vazia em {label}.")
            continue
        if "\ufffd" in extracted or "\x00" in extracted:
            errors.append(f"Caracteres corrompidos (mojibake/null) detectados em {label}.")
        if cv_data.header.full_name not in extracted:
            errors.append(
                f"Nome do candidato ({cv_data.header.full_name!r}) não encontrado em {label}."
            )

        titles = section_titles_for_language(cv_data.language)
        expected_sections = [titles["summary"], titles["skills"]]
        if cv_data.experiences:
            expected_sections.append(titles["experience"])
        expected_sections.append(titles["education"])
        if cv_data.projects:
            expected_sections.append(titles["projects"])

        last_pos = -1
        for sec_title in expected_sections:
            pos = extracted.find(sec_title)
            if pos == -1:
                errors.append(f"Seção {sec_title!r} não extraída em {label}.")
            elif pos <= last_pos:
                errors.append(f"Ordem linear de leitura violada na seção {sec_title!r} ({label}).")
            else:
                last_pos = pos

    return GateResult(
        gate=5,
        name="Visual & ATS",
        passed=len(errors) == 0,
        errors=tuple(errors),
        details={
            "fonts": [f.name for f in cv_fonts],
            "raw_chars": len(raw_text),
            "layout_chars": len(layout_text),
        },
    )


def verify_cv(
    *,
    cv_data: CVData,
    tex_path: Path | str,
    evidence_graph: EvidenceGraph,
    template_path: Path | str = DEFAULT_TEMPLATE_RELPATH,
    baseline_path: Path | str = DEFAULT_BASELINE_PATH,
    output_pdf_path: Path | str | None = None,
    report_path: Path | str | None = None,
    required_skills: Sequence[str] = (),
    llm_usage: Mapping[str, Any] | None = None,
) -> VerificationReport:
    """Executa os 5 gates fail-closed, grava `verification_report.json` e promove o PDF."""
    resolved_tex = Path(tex_path).expanduser()
    resolved_template = Path(template_path).expanduser()
    resolved_baseline = Path(baseline_path).expanduser()

    baseline = ensure_baseline(
        template_path=resolved_template,
        baseline_path=resolved_baseline,
    )

    gate2 = _run_gate_2_determinism_and_template(
        cv_data=cv_data,
        tex_path=resolved_tex,
        template_path=resolved_template,
        baseline=baseline,
    )

    pdf_sha256: str | None = None
    with tempfile.TemporaryDirectory(prefix="ff_jobs_verify_") as work_dir_str:
        work_dir = Path(work_dir_str)
        gate3, tmp_pdf = _run_gate_3_compilation_and_typography(
            tex_path=resolved_tex,
            baseline=baseline,
            work_dir=work_dir,
        )

        if tmp_pdf is not None and tmp_pdf.is_file():
            pdf_sha256 = _sha256_bytes(tmp_pdf.read_bytes())
            gate4, pdf_text = _run_gate_4_geometry_and_links(tmp_pdf, baseline, cv_data)
            gate5 = _run_gate_5_visual_and_ats(tmp_pdf, cv_data, baseline)
        else:
            pdf_text = ""
            gate4 = GateResult(
                gate=4,
                name="Geometria & Links",
                passed=False,
                errors=("PDF indisponível devido a falha de compilação no Gate 3.",),
            )
            gate5 = GateResult(
                gate=5,
                name="Visual & ATS",
                passed=False,
                errors=("PDF indisponível devido a falha de compilação no Gate 3.",),
            )

        tex_source = resolved_tex.read_bytes().decode("utf-8")
        gate1 = _run_gate_1_grounding(
            cv_data=cv_data,
            graph=evidence_graph,
            tex_source=tex_source,
            pdf_text=pdf_text,
            required_skills=required_skills,
        )

        gates = (gate1, gate2, gate3, gate4, gate5)
        passed_count = sum(1 for g in gates if g.passed)
        all_passed = passed_count == len(gates)

        if all_passed and output_pdf_path is not None and tmp_pdf is not None:
            target_pdf = Path(output_pdf_path).expanduser()
            if target_pdf.resolve().parent == resolved_template.resolve().parent:
                raise ValueError("É proibido gravar PDFs dentro de 'templates/'.")
            target_pdf.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(tmp_pdf, target_pdf)

    cv_data_bytes = json.dumps(
        cv_data.model_dump(mode="json"),
        ensure_ascii=False,
        sort_keys=True,
    ).encode("utf-8")
    evidence_bytes = json.dumps(
        evidence_graph.model_dump(mode="json"),
        ensure_ascii=False,
        sort_keys=True,
    ).encode("utf-8")

    sha_map: dict[str, str | None] = {
        "template_tex": _sha256_bytes(resolved_template.read_bytes()),
        "baseline_json": _sha256_bytes(resolved_baseline.read_bytes()),
        "evidence_graph": _sha256_bytes(evidence_bytes),
        "cv_data": _sha256_bytes(cv_data_bytes),
        "cv_tex": _sha256_bytes(resolved_tex.read_bytes()),
        "cv_pdf": pdf_sha256 if all_passed else None,
    }

    report = VerificationReport(
        passed=all_passed,
        passed_gates=passed_count,
        total_gates=5,
        sha256=sha_map,
        gates=gates,
        llm_usage=dict(llm_usage) if llm_usage is not None else None,
    )

    if report_path is not None:
        target_report = Path(report_path).expanduser()
        target_report.parent.mkdir(parents=True, exist_ok=True)
        target_report.write_text(
            json.dumps(report.to_json_dict(), ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )

    return report
