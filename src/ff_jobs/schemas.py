"""Schemas Pydantic v2 estritos (`extra="forbid"`) para evidências, triagem e currículo."""

from __future__ import annotations

import re
from collections.abc import Sequence
from enum import StrEnum
from typing import Annotated, Final, Literal

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    field_validator,
    model_validator,
)

MAX_EXPERIENCES = 3
MAX_PROJECTS = 3
MAX_PROJECT_SUMMARY_CHARS = 150
MIN_SUMMARY_CHARS = 400
MAX_SUMMARY_CHARS = 600
MAX_SUMMARY_LINES = 5
MIN_EXPERIENCE_BULLETS = 2
MAX_EXPERIENCE_BULLETS = 5

# Sinônimos lexicais estritos da MESMA tecnologia/pacote (nunca infere frameworks distintos)
_LEXICAL_SYNONYMS: dict[str, str] = {
    "postgresql": "postgres",
    "postgres": "postgres",
    "golang": "go",
    "node.js": "nodejs",
    "nodejs": "nodejs",
    "k8s": "kubernetes",
    "c++": "cpp",
    "cpp": "cpp",
    "c#": "csharp",
    "csharp": "csharp",
    "pyyaml": "pyyaml",
    "pymupdf": "pymupdf",
    "fitz": "pymupdf",
    "scikit-learn": "scikit-learn",
    "sklearn": "scikit-learn",
    "beautifulsoup4": "beautifulsoup4",
    "bs4": "beautifulsoup4",
    "pillow": "pillow",
    "google cloud": "gcp",
    "google cloud platform": "gcp",
    "amazon web services": "aws",
    "aws s3": "amazon-s3",
    "s3": "amazon-s3",
    "ci/cd": "ci-cd",
    "cicd": "ci-cd",
    "springboot": "spring-boot",
    "spring boot": "spring-boot",
    "spring-boot": "spring-boot",
    "spring security": "spring-security",
    "spring-security": "spring-security",
    "junit5": "junit",
    "junit 5": "junit",
    "junit-5": "junit",
    "junit": "junit",
    "jakarta persistence": "jpa",
    "spring data jpa": "jpa",
    "hibernate/jpa": "jpa",
    "openapi": "openapi",
    "swagger": "openapi",
    "openapi/swagger": "openapi",
    "oauth 2.0": "oauth2",
    "oauth-2.0": "oauth2",
    "oauth 2": "oauth2",
    "oauth-2": "oauth2",
    "oauth2": "oauth2",
    "rest": "rest-api",
    "rest api": "rest-api",
    "rest apis": "rest-api",
    "restful api": "rest-api",
    "restful apis": "rest-api",
    "apis rest": "rest-api",
    "python 3": "python",
    "python3": "python",
    "java 8": "java",
    "java 11": "java",
    "java 17": "java",
    "java 21": "java",
    "java 8+": "java",
    "java 11+": "java",
    "java 17+": "java",
    "java 21+": "java",
    "microsservicos": "microservices",
    "microsserviços": "microservices",
    "microservices": "microservices",
    "inglês intermediário (b1)": "english-b1",
    "ingles intermediario (b1)": "english-b1",
    "inglês (b1)": "english-b1",
    "ingles (b1)": "english-b1",
    "inglês b1": "english-b1",
    "ingles b1": "english-b1",
    "english (b1)": "english-b1",
    "english b1": "english-b1",
    "intermediate english (b1)": "english-b1",
    "inglês intermediário-avançado (b2)": "english-b2",
    "ingles intermediario-avancado (b2)": "english-b2",
    "inglês (b2)": "english-b2",
    "ingles (b2)": "english-b2",
    "inglês b2": "english-b2",
    "ingles b2": "english-b2",
    "english (b2)": "english-b2",
    "english b2": "english-b2",
    "upper-intermediate english (b2)": "english-b2",
    "inglês avançado (c1)": "english-c1",
    "ingles avancado (c1)": "english-c1",
    "inglês (c1)": "english-c1",
    "ingles (c1)": "english-c1",
    "inglês c1": "english-c1",
    "ingles c1": "english-c1",
    "inglês avançado": "english-c1",
    "ingles avancado": "english-c1",
    "english (c1)": "english-c1",
    "english c1": "english-c1",
    "advanced english (c1)": "english-c1",
    "advanced english": "english-c1",
    "english: advanced (c1)": "english-c1",
    "inglês: avançado (c1)": "english-c1",
    "inglês fluente (c2)": "english-c2",
    "ingles fluente (c2)": "english-c2",
    "inglês (c2)": "english-c2",
    "ingles (c2)": "english-c2",
    "inglês c2": "english-c2",
    "ingles c2": "english-c2",
    "inglês fluente": "english-c2",
    "ingles fluente": "english-c2",
    "english (c2)": "english-c2",
    "english c2": "english-c2",
    "fluent english (c2)": "english-c2",
    "fluent english": "english-c2",
    "proficient english (c2)": "english-c2",
}

_ENGLISH_PROFICIENCY_CANONICALS: frozenset[str] = frozenset(
    {"english-b1", "english-b2", "english-c1", "english-c2"}
)


def is_english_proficiency_term(raw: str) -> bool:
    """Indica se o termo representa nível de proficiência em inglês normalizado."""
    return normalize_term(raw) in _ENGLISH_PROFICIENCY_CANONICALS


def normalize_term(raw: str) -> str:
    """Normaliza termo técnico para lookup determinístico sem inferência semântica."""
    cleaned = raw.strip().lower()
    if not cleaned:
        return ""
    if cleaned in _LEXICAL_SYNONYMS:
        return _LEXICAL_SYNONYMS[cleaned]
    collapsed = re.sub(r"[\s_]+", "-", cleaned)
    if collapsed in _LEXICAL_SYNONYMS:
        return _LEXICAL_SYNONYMS[collapsed]
    return collapsed


def _require_non_blank(value: str) -> str:
    stripped = value.strip()
    if not stripped:
        raise ValueError("O campo textual não pode ser vazio ou conter apenas espaços.")
    return stripped


NonBlankStr = Annotated[str, AfterValidator(_require_non_blank)]


class StrictSchema(BaseModel):
    """Classe base Pydantic v2 estrita com `extra='forbid'` e imutabilidade."""

    model_config = ConfigDict(
        extra="forbid",
        frozen=True,
        validate_default=True,
    )


class EvidenceItem(StrictSchema):
    """Evidência atômica verificável no código autoral ou declarada em métricas de negócio."""

    id: NonBlankStr
    term: NonBlankStr
    source_type: Literal["code_authored", "declared_metric"]
    pointer: NonBlankStr
    repo: str | None = None
    verified_import: StrictBool

    @model_validator(mode="after")
    def _validate_code_authored_invariants(self) -> EvidenceItem:
        if self.source_type == "code_authored":
            if self.repo is None or not self.repo.strip():
                raise ValueError("Itens 'code_authored' exigem o campo 'repo' preenchido.")
            if not self.verified_import:
                raise ValueError(
                    "Itens 'code_authored' no grafo final exigem 'verified_import=True'."
                )
        return self


class EvidenceGraph(StrictSchema):
    """Grafo completo de evidências com hashes de cache e lookup indexado."""

    repos_head_sha: dict[str, str] = Field(default_factory=dict)
    repos_urls: dict[str, str] = Field(default_factory=dict)
    metrics_sha256: str | None = None
    git_author: str | None = None
    items: list[EvidenceItem] = Field(default_factory=list)

    @model_validator(mode="after")
    def _ensure_unique_ids(self) -> EvidenceGraph:
        seen: set[str] = set()
        for item in self.items:
            if item.id in seen:
                raise ValueError(f"ID de evidência duplicado no EvidenceGraph: {item.id!r}")
            seen.add(item.id)
        return self

    def get_by_id(self, evidence_id: str) -> EvidenceItem | None:
        """Retorna o `EvidenceItem` correspondente a `evidence_id`, ou `None`."""
        target = evidence_id.strip()
        for item in self.items:
            if item.id == target:
                return item
        return None

    def has_id(self, evidence_id: str) -> bool:
        """Verifica se `evidence_id` existe no grafo."""
        return self.get_by_id(evidence_id) is not None

    def find_by_term(
        self,
        term: str,
        *,
        only_code_authored: bool = False,
    ) -> list[EvidenceItem]:
        """Busca todas as evidências cujo termo normalizado coincide com `term`."""
        target = normalize_term(term)
        if not target:
            return []
        matches: list[EvidenceItem] = []
        for item in self.items:
            if only_code_authored and item.source_type != "code_authored":
                continue
            if normalize_term(item.term) == target:
                matches.append(item)
        return matches

    def has_term(self, term: str, *, only_code_authored: bool = False) -> bool:
        """Indica se `term` possui cobertura comprovada no grafo."""
        return bool(self.find_by_term(term, only_code_authored=only_code_authored))


SalarySource = Literal["announced", "estimated"]
SalaryPeriod = Literal["monthly", "yearly", "hourly", "daily"]

ISO_4217_CURRENCIES: Final[frozenset[str]] = frozenset(
    {
        "BRL",
        "USD",
        "EUR",
        "GBP",
        "CAD",
        "AUD",
        "CHF",
        "SEK",
        "NOK",
        "DKK",
        "PLN",
        "MXN",
        "ARS",
        "CLP",
        "COP",
        "UYU",
        "PEN",
        "JPY",
        "SGD",
        "ILS",
        "INR",
    }
)


class SalaryInfo(StrictSchema):
    """Faixa salarial normalizada para valor mensal na moeda ISO-4217 do país da empresa."""

    source: SalarySource
    country: NonBlankStr
    currency: NonBlankStr
    monthly_min: float = Field(gt=0.0)
    monthly_max: float = Field(gt=0.0)
    original_period: SalaryPeriod = "monthly"
    confidence: float = Field(ge=0.0, le=1.0)
    rationale: NonBlankStr
    hiring_model_context: Literal["clt", "pj", "eor"] | None = None

    @field_validator("country")
    @classmethod
    def _normalize_country_code(cls, value: str) -> str:
        upper = value.strip().upper()
        if not re.fullmatch(r"[A-Z]{2,5}", upper):
            raise ValueError(f"Código de país/região inválido em SalaryInfo: {value!r}")
        return upper

    @field_validator("currency")
    @classmethod
    def _validate_iso_4217(cls, value: str) -> str:
        upper = value.strip().upper()
        if upper not in ISO_4217_CURRENCIES:
            raise ValueError(
                f"Moeda fora do catálogo ISO-4217 suportado: {value!r} "
                f"(esperado ex.: BRL, USD, EUR, GBP, CAD)."
            )
        return upper

    @model_validator(mode="after")
    def _validate_bounds_and_contract_coherence(self) -> SalaryInfo:
        if self.monthly_min > self.monthly_max:
            raise ValueError(
                f"Faixa salarial inválida: monthly_min ({self.monthly_min}) > "
                f"monthly_max ({self.monthly_max})."
            )
        if (
            self.country == "BR"
            and self.hiring_model_context == "clt"
            and self.currency != "BRL"
        ):
            raise ValueError(
                "Incoerência contratual: regime CLT doméstico no Brasil (country='BR') "
                f"exige moeda 'BRL' (recebido {self.currency!r})."
            )
        if (
            self.currency == "BRL"
            and self.hiring_model_context == "clt"
            and self.monthly_max > 150_000.0
        ):
            raise ValueError(
                f"Teto mensal incoerente para CLT em BRL: monthly_max={self.monthly_max:.2f}."
            )
        if self.source == "estimated" and self.confidence >= 0.80:
            raise ValueError(
                "Estimativas salariais ('estimated') devem manter confidence < 0.80 "
                f"(recebido {self.confidence:.2f})."
            )
        return self


class DismissSource(StrEnum):
    """Origem canônica de um descarte ou esgotamento de build em `jobs.dismiss_source`."""

    CUTOFF = "cutoff"
    MANUAL = "manual"
    REMOTE = "remote"
    BUILD_EXHAUSTED = "build_exhausted"


class DismissReasonCode(StrEnum):
    """Código estruturado do motivo de descarte em `jobs.dismiss_reason_code`."""

    HARD_BLOCKER = "hard_blocker"
    HARD_EXCLUSION = "hard_exclusion"
    LOW_COVERAGE = "low_coverage"
    BUILD_FAILED = "build_failed"
    MANUAL = "manual"
    REMOTE_CLOSED = "remote_closed"


class CutoffDetails(StrictSchema):
    """Snapshot auditável da avaliação do Hard-Blocker Gate (`jobs.cutoff_details_json`)."""

    approved: StrictBool
    reason_code: DismissReasonCode | None = None
    must_have_coverage: float = Field(ge=0.0, le=1.0)
    weighted_score: float = Field(ge=0.0, le=1.0)
    min_must_have_score: float = Field(ge=0.0, le=1.0)
    matched_must_haves: list[str] = Field(default_factory=list)
    missing_must_haves: list[str] = Field(default_factory=list)
    triggered_hard_blockers: list[str] = Field(default_factory=list)
    triggered_hard_exclusions: list[str] = Field(default_factory=list)
    reasons: list[str] = Field(default_factory=list)


class CutoffDecision(StrictSchema):
    """Decisão determinística do Hard-Blocker Gate sobre uma vaga."""

    approved: StrictBool
    must_have_coverage: float
    weighted_score: float
    matched_must_haves: list[str] = Field(default_factory=list)
    missing_must_haves: list[str] = Field(default_factory=list)
    reasons: list[str] = Field(default_factory=list)
    min_must_have_score: float = Field(default=0.60, ge=0.0, le=1.0)
    triggered_hard_blockers: list[str] = Field(default_factory=list)
    triggered_hard_exclusions: list[str] = Field(default_factory=list)
    reason_code: DismissReasonCode | None = None

    def to_cutoff_details(self) -> CutoffDetails:
        """Converte a decisão para o payload persistido em `jobs.cutoff_details_json`."""
        return CutoffDetails(
            approved=self.approved,
            reason_code=self.reason_code,
            must_have_coverage=self.must_have_coverage,
            weighted_score=self.weighted_score,
            min_must_have_score=self.min_must_have_score,
            matched_must_haves=list(self.matched_must_haves),
            missing_must_haves=list(self.missing_must_haves),
            triggered_hard_blockers=list(self.triggered_hard_blockers),
            triggered_hard_exclusions=list(self.triggered_hard_exclusions),
            reasons=list(self.reasons),
        )


class JobSpec(StrictSchema):
    """Decomposição estruturada dos requisitos da vaga para triagem e corte."""

    hard_blockers: list[NonBlankStr] = Field(default_factory=list)
    must_haves: list[NonBlankStr] = Field(default_factory=list)
    nice_to_haves: list[NonBlankStr] = Field(default_factory=list)
    detected_language: Literal["pt", "en"] = "pt"
    salary_info: SalaryInfo | None = None

    @field_validator("detected_language", mode="before")
    @classmethod
    def _normalize_language(cls, value: object) -> object:
        if isinstance(value, str):
            lowered = value.strip().lower()
            if lowered in ("pt", "pt-br", "portuguese", "portugues", "português"):
                return "pt"
            if lowered in ("en", "en-us", "en-gb", "english", "ingles", "inglês"):
                return "en"
        return value

    def _dedup_requirements(self, reqs: Sequence[str]) -> list[str]:
        seen: set[str] = set()
        ordered: list[str] = []
        for req in reqs:
            norm = normalize_term(req)
            if norm and norm not in seen:
                seen.add(norm)
                ordered.append(req.strip())
        return ordered

    def must_have_coverage(self, graph: EvidenceGraph) -> float:
        """Calcula deterministicamente a fração `[0.0, 1.0]` de `must_haves` cobertos pelo grafo."""
        unique_must = self._dedup_requirements(self.must_haves)
        if not unique_must:
            return 1.0
        matched = sum(1 for req in unique_must if graph.has_term(req))
        return matched / len(unique_must)

    def weighted_match_score(self, graph: EvidenceGraph) -> float:
        """Calcula score ponderado (`must_haves` peso 2, `nice_to_haves` peso 1)."""
        unique_must = self._dedup_requirements(self.must_haves)
        unique_nice = self._dedup_requirements(self.nice_to_haves)
        total_weight = 2 * len(unique_must) + len(unique_nice)
        if total_weight == 0:
            return 1.0
        matched_weight = 2 * sum(1 for req in unique_must if graph.has_term(req)) + sum(
            1 for req in unique_nice if graph.has_term(req)
        )
        return matched_weight / total_weight

    def evaluate_cutoff(
        self,
        graph: EvidenceGraph,
        *,
        min_must_have_score: float = 0.60,
        hard_exclusions: Sequence[str] = (),
        job_text: str = "",
    ) -> CutoffDecision:
        """Aplica o Hard-Blocker Gate e retorna a decisão auditável de corte."""
        if not 0.0 <= min_must_have_score <= 1.0:
            raise ValueError("O parâmetro 'min_must_have_score' deve estar entre 0.0 e 1.0.")

        unique_must = self._dedup_requirements(self.must_haves)
        matched_must = [req for req in unique_must if graph.has_term(req)]
        missing_must = [req for req in unique_must if not graph.has_term(req)]
        coverage = 1.0 if not unique_must else len(matched_must) / len(unique_must)
        weighted = self.weighted_match_score(graph)

        reasons: list[str] = []
        triggered_hard_blockers: list[str] = []
        for blocker in self.hard_blockers:
            triggered_hard_blockers.append(blocker)
            reasons.append(f"Hard blocker: {blocker}")

        triggered_hard_exclusions: list[str] = []
        if job_text and hard_exclusions:
            lowered_text = job_text.lower()
            for exclusion in hard_exclusions:
                cleaned_exc = exclusion.strip()
                if cleaned_exc and cleaned_exc.lower() in lowered_text:
                    triggered_hard_exclusions.append(cleaned_exc)
                    reasons.append(f"Hard exclusion detectada no anúncio: {cleaned_exc}")

        if coverage < min_must_have_score:
            detail_parts: list[str] = []
            if matched_must:
                detail_parts.append(f"matched: {', '.join(matched_must[:8])}")
            if missing_must:
                detail_parts.append(f"missing: {', '.join(missing_must[:8])}")
            detail_suffix = f" ({'; '.join(detail_parts)})" if detail_parts else ""
            reasons.append(
                f"Cobertura de must_haves insuficiente: "
                f"{coverage:.2f} < {min_must_have_score:.2f}{detail_suffix}"
            )

        reason_code: DismissReasonCode | None = None
        if triggered_hard_blockers:
            reason_code = DismissReasonCode.HARD_BLOCKER
        elif triggered_hard_exclusions:
            reason_code = DismissReasonCode.HARD_EXCLUSION
        elif coverage < min_must_have_score:
            reason_code = DismissReasonCode.LOW_COVERAGE

        return CutoffDecision(
            approved=len(reasons) == 0,
            must_have_coverage=coverage,
            weighted_score=weighted,
            matched_must_haves=matched_must,
            missing_must_haves=missing_must,
            reasons=reasons,
            min_must_have_score=min_must_have_score,
            triggered_hard_blockers=triggered_hard_blockers,
            triggered_hard_exclusions=triggered_hard_exclusions,
            reason_code=reason_code,
        )


class CVContactItem(StrictSchema):
    """Item individual da barra de contatos em `\\cvheader`."""

    label: NonBlankStr
    url: str | None = None

    @field_validator("url")
    @classmethod
    def _clean_optional_url(cls, value: str | None) -> str | None:
        if value is None:
            return None
        stripped = value.strip()
        return stripped if stripped else None


class CVHeader(StrictSchema):
    """Slot de cabeçalho (`\\cvheader{Nome}{Contatos}`)."""

    full_name: NonBlankStr
    contacts: list[CVContactItem] = Field(min_length=1)


class CVSkillItem(StrictSchema):
    """Tecnologia/competência na seção Habilidades com `evidence_ref` obrigatório."""

    name: NonBlankStr
    evidence_ref: NonBlankStr
    highlight: StrictBool = True


class CVSkillCategory(StrictSchema):
    """Linha (`\\item`) de habilidades agrupadas por afinidade e separadas por `\\cvsep`."""

    category: str | None = None
    items: list[CVSkillItem] = Field(min_length=1)


class CVBullet(StrictSchema):
    """Bullet de experiência profissional com `evidence_ref` obrigatório."""

    text: NonBlankStr
    evidence_ref: NonBlankStr
    highlights: list[NonBlankStr] = Field(default_factory=list)
    supporting_evidence_refs: list[NonBlankStr] = Field(default_factory=list)


class CVExperience(StrictSchema):
    """Slot de experiência profissional (`\\cvjob` + `cvitemize`)."""

    role: NonBlankStr
    company: NonBlankStr
    location: NonBlankStr
    period: NonBlankStr
    bullets: list[CVBullet] = Field(min_length=1, max_length=MAX_EXPERIENCE_BULLETS)


class CVEducation(StrictSchema):
    """Slot de formação acadêmica (`\\cveducation{#1}{#2}{#3}{#4}`)."""

    degree: NonBlankStr
    institution: NonBlankStr
    period: NonBlankStr
    details: str = ""


class CVProject(StrictSchema):
    """Slot de projeto (`\\cvproject{#1}{#2}{#3}{#4}`) com resumo <= 150 caracteres."""

    name: NonBlankStr
    summary: NonBlankStr
    url: str = ""
    link_label: str = "GitHub"
    evidence_ref: NonBlankStr
    highlights: list[NonBlankStr] = Field(default_factory=list)
    supporting_evidence_refs: list[NonBlankStr] = Field(default_factory=list)

    @field_validator("summary")
    @classmethod
    def _validate_summary_length_and_single_line(cls, value: str) -> str:
        if "\n" in value or "\r" in value:
            raise ValueError(
                "O resumo do projeto deve conter uma única frase sem quebras de linha."
            )
        if len(value) > MAX_PROJECT_SUMMARY_CHARS:
            raise ValueError(
                f"O resumo do projeto excede {MAX_PROJECT_SUMMARY_CHARS} caracteres "
                f"(tamanho={len(value)})."
            )
        return value


class CVData(StrictSchema):
    """Representação intermediária estrita aderente aos slots de `templates/ats_optmized.tex`."""

    language: Literal["pt", "en"] = "pt"
    header: CVHeader
    summary: NonBlankStr
    summary_highlights: list[NonBlankStr] = Field(default_factory=list)
    skills: list[CVSkillCategory] = Field(min_length=1, max_length=6)
    experiences: list[CVExperience] = Field(
        default_factory=list,
        max_length=MAX_EXPERIENCES,
    )
    education: list[CVEducation] = Field(min_length=1, max_length=3)
    projects: list[CVProject] = Field(
        default_factory=list,
        max_length=MAX_PROJECTS,
    )
    unsupported_requirements: list[NonBlankStr] = Field(default_factory=list)

    def all_evidence_refs(self) -> tuple[str, ...]:
        """Retorna todos os `evidence_ref` referenciados em skills, bullets e projetos."""
        refs: list[str] = []
        for category in self.skills:
            for skill in category.items:
                refs.append(skill.evidence_ref)
        for exp in self.experiences:
            for bullet in exp.bullets:
                refs.append(bullet.evidence_ref)
                refs.extend(bullet.supporting_evidence_refs)
        for proj in self.projects:
            refs.append(proj.evidence_ref)
            refs.extend(proj.supporting_evidence_refs)
        return tuple(refs)


_SHA256_HEX_RE = re.compile(r"^[0-9a-fA-F]{64}$")


def _clean_optional_str(value: str | None) -> str | None:
    if value is None:
        return None
    stripped = value.strip()
    return stripped if stripped else None


class EmailCategory(StrEnum):
    """Categorias canônicas de classificação de e-mails de recrutamento."""

    APPLICATION_SENT = "APPLICATION_SENT"
    ASSESSMENT = "ASSESSMENT"
    INTERVIEW = "INTERVIEW"
    OFFER = "OFFER"
    REJECTION = "REJECTION"
    OTHER_UPDATE = "OTHER_UPDATE"
    NOT_RECRUITMENT = "NOT_RECRUITMENT"


class ApplicationStage(StrEnum):
    """Etapas ortogonais da candidatura projetadas em `jobs.stage`."""

    APPLIED_CONFIRMED = "APPLIED_CONFIRMED"
    ASSESSMENT = "ASSESSMENT"
    INTERVIEW = "INTERVIEW"
    OFFER = "OFFER"
    REJECTED = "REJECTED"
    WITHDRAWN = "WITHDRAWN"


class CalendarInvite(StrictSchema):
    """Metadados estruturados extraídos de anexos/partes `text/calendar` (`.ics`)."""

    method: str | None = None
    summary: str | None = None
    dtstart: str | None = None
    dtend: str | None = None
    organizer: str | None = None
    status: str | None = None
    uid: str | None = None

    @field_validator("method", "status")
    @classmethod
    def _normalize_upper_token(cls, value: str | None) -> str | None:
        cleaned = _clean_optional_str(value)
        return cleaned.upper() if cleaned is not None else None

    @field_validator("summary", "dtstart", "dtend", "organizer", "uid")
    @classmethod
    def _normalize_optional_text(cls, value: str | None) -> str | None:
        return _clean_optional_str(value)


class RawEmailEnvelope(StrictSchema):
    """Envelope RFC 5322 sanitizado e imutável persistido no Event Store (`email_messages`)."""

    message_id: NonBlankStr
    uid: int | None = Field(default=None, ge=0)
    folder: NonBlankStr = "INBOX"
    in_reply_to: str | None = None
    references: list[NonBlankStr] = Field(default_factory=list)
    thread_root_id: NonBlankStr
    sender: NonBlankStr
    sender_name: str | None = None
    recipient: str | None = None
    subject: str = ""
    received_at: NonBlankStr
    dkim_domain: str | None = None
    return_path: str | None = None
    auto_submitted: str | None = None
    list_unsubscribe: str | None = None
    is_bulk_list: StrictBool = False
    calendar_invites: list[CalendarInvite] = Field(default_factory=list)
    body_sanitized: str = ""
    raw_sha256: NonBlankStr

    @model_validator(mode="before")
    @classmethod
    def _default_thread_root_id(cls, data: object) -> object:
        if isinstance(data, dict):
            raw_root = data.get("thread_root_id")
            if raw_root is None or (isinstance(raw_root, str) and not raw_root.strip()):
                message_id = data.get("message_id")
                if isinstance(message_id, str) and message_id.strip():
                    updated = dict(data)
                    updated["thread_root_id"] = message_id.strip()
                    return updated
        return data

    @field_validator(
        "in_reply_to",
        "sender_name",
        "recipient",
        "return_path",
        "auto_submitted",
        "list_unsubscribe",
    )
    @classmethod
    def _normalize_optional_headers(cls, value: str | None) -> str | None:
        return _clean_optional_str(value)

    @field_validator("dkim_domain")
    @classmethod
    def _normalize_dkim_domain(cls, value: str | None) -> str | None:
        cleaned = _clean_optional_str(value)
        return cleaned.lower() if cleaned is not None else None

    @field_validator("raw_sha256")
    @classmethod
    def _validate_raw_sha256(cls, value: str) -> str:
        if not _SHA256_HEX_RE.match(value):
            raise ValueError(
                "O campo 'raw_sha256' deve ser um hash SHA-256 hexadecimal (64 chars)."
            )
        return value.lower()


class EmailClassification(StrictSchema):
    """Classificação versionada e auditável produzida por heurística determinística ou LLM."""

    category: EmailCategory
    classifier_source: Literal["deterministic", "llm"]
    classifier_version: NonBlankStr
    evidence_quote: str = ""
    confidence: float = Field(ge=0.0, le=1.0)
    company: str | None = None
    role: str | None = None
    event_date: str | None = None
    next_step: str | None = None
    needs_review: StrictBool = False
    prompt_sha256: str | None = None
    application_key: str | None = None
    job_slug: str | None = None

    @field_validator("evidence_quote")
    @classmethod
    def _strip_evidence_quote(cls, value: str) -> str:
        return value.strip()

    @field_validator(
        "company",
        "role",
        "event_date",
        "next_step",
        "application_key",
        "job_slug",
    )
    @classmethod
    def _clean_optional_fields(cls, value: str | None) -> str | None:
        return _clean_optional_str(value)

    @field_validator("prompt_sha256")
    @classmethod
    def _validate_prompt_sha256(cls, value: str | None) -> str | None:
        cleaned = _clean_optional_str(value)
        if cleaned is None:
            return None
        if not _SHA256_HEX_RE.match(cleaned):
            raise ValueError(
                "O campo 'prompt_sha256' deve ser um hash SHA-256 hexadecimal (64 chars)."
            )
        return cleaned.lower()


class CompanyFunnelMetrics(StrictSchema):
    """Métricas agregadas do funil de candidaturas para uma empresa específica."""

    company: NonBlankStr
    applications: int = Field(default=0, ge=0)
    responses: int = Field(default=0, ge=0)
    assessments: int = Field(default=0, ge=0)
    interviews: int = Field(default=0, ge=0)
    offers: int = Field(default=0, ge=0)
    rejections: int = Field(default=0, ge=0)
    ghosted: int = Field(default=0, ge=0)


class FunnelMetrics(StrictSchema):
    """Métricas consolidadas do funil de candidaturas deduplicadas por `application_key`."""

    total_applications: int = Field(default=0, ge=0)
    total_responses: int = Field(default=0, ge=0)
    total_assessments: int = Field(default=0, ge=0)
    total_interviews: int = Field(default=0, ge=0)
    total_offers: int = Field(default=0, ge=0)
    rejection_count: int = Field(default=0, ge=0)
    withdrawn_count: int = Field(default=0, ge=0)
    ghosted_count: int = Field(default=0, ge=0)
    needs_review_count: int = Field(default=0, ge=0)
    response_rate: float = Field(default=0.0, ge=0.0, le=1.0)
    interview_rate: float = Field(default=0.0, ge=0.0, le=1.0)
    offer_rate: float = Field(default=0.0, ge=0.0, le=1.0)
    rejection_rate: float = Field(default=0.0, ge=0.0, le=1.0)
    median_days_to_response: float | None = Field(default=None, ge=0.0)
    median_days_to_rejection: float | None = Field(default=None, ge=0.0)
    by_company: list[CompanyFunnelMetrics] = Field(default_factory=list)
    computed_at: str | None = None


GapClassification = Literal["potential_indexing_or_synonym_gap", "portfolio_gap"]


class RejectedCountBucket(StrictSchema):
    """Bucket de contagem e participação relativa em `RejectedReport`."""

    key: NonBlankStr
    count: int = Field(ge=0)
    share: float = Field(ge=0.0, le=1.0)


class MissingMustHaveStat(StrictSchema):
    """Estatística de `must_have` ausente com classificação anti-alucinação."""

    canonical_term: NonBlankStr
    display_term: NonBlankStr
    count: int = Field(ge=1)
    job_slugs: list[NonBlankStr] = Field(default_factory=list)
    gap_type: GapClassification
    gap_hint: NonBlankStr


class NearMissJob(StrictSchema):
    """Vaga barrada por `low_coverage` dentro da janela `near_miss_delta`."""

    slug: NonBlankStr
    company: str = ""
    title: str = ""
    coverage: float = Field(ge=0.0, le=1.0)
    min_must_have_score: float = Field(ge=0.0, le=1.0)
    gap_to_cutoff: float = Field(ge=0.0, le=1.0)
    weighted_score: float | None = Field(default=None, ge=0.0, le=1.0)
    missing_must_haves: list[str] = Field(default_factory=list)
    matched_must_haves: list[str] = Field(default_factory=list)
    salary_display: str | None = None
    is_legacy: StrictBool = False
    updated_at: str = ""


class RejectedJobEntry(StrictSchema):
    """Resumo tabular de uma vaga ignorada/descartada no relatório analítico."""

    slug: NonBlankStr
    company: str = ""
    title: str = ""
    dismiss_source: NonBlankStr
    dismiss_reason_code: NonBlankStr
    match_score: float | None = None
    must_have_coverage: float | None = None
    attempts: int = Field(default=0, ge=0)
    salary_display: str | None = None
    reason_summary: str = ""
    is_legacy: StrictBool = False
    updated_at: str = ""


class RejectedReport(StrictSchema):
    """Relatório determinístico consolidado de vagas ignoradas (`ff-jobs rejected`)."""

    total_rejected: int = Field(default=0, ge=0)
    cutoff_count: int = Field(default=0, ge=0)
    build_exhausted_count: int = Field(default=0, ge=0)
    manual_count: int = Field(default=0, ge=0)
    remote_count: int = Field(default=0, ge=0)
    legacy_count: int = Field(default=0, ge=0)
    near_miss_delta: float = Field(default=0.15, ge=0.0, le=1.0)
    since_days: int | None = Field(default=None, ge=1)
    source_filter: str | None = None
    reason_filter: str | None = None
    by_source: list[RejectedCountBucket] = Field(default_factory=list)
    by_reason_code: list[RejectedCountBucket] = Field(default_factory=list)
    missing_must_haves: list[MissingMustHaveStat] = Field(default_factory=list)
    near_misses: list[NearMissJob] = Field(default_factory=list)
    items: list[RejectedJobEntry] = Field(default_factory=list)
    computed_at: str | None = None
