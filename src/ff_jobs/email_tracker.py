"""Classificador híbrido (Tier 1/2 grounded), reconciliador por thread e replay comutativo."""

from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from email.utils import parseaddr
from typing import Any, Final, Protocol, runtime_checkable
from urllib.parse import urlsplit

from ff_jobs.config import EmailConfig
from ff_jobs.db import EmailClassificationRecord, EmailMessageRecord, JobRecord, JobRepository
from ff_jobs.email_client import (
    EmailProvider,
    detect_bulk_noise,
    parse_raw_email,
    scrub_pii,
)
from ff_jobs.rebase import CATEGORY_TO_REBASE_STAGE, RebaseClient
from ff_jobs.schemas import (
    MAX_PROXIMO_PASSO_CHARS,
    ApplicationStage,
    EmailCategory,
    EmailClassification,
    ExternalJobUpsertPayload,
    RawEmailEnvelope,
    canonical_external_application_key,
    validate_uuid4,
)

DETERMINISTIC_CLASSIFIER_VERSION: Final[str] = "det-v1"
MIN_EVIDENCE_QUOTE_CHARS: Final[int] = 6

# Ordem monotônica de precedência de etapas (operação join comutativa/associativa/idempotente)
STAGE_PRECEDENCE: Final[dict[ApplicationStage, int]] = {
    ApplicationStage.APPLIED_CONFIRMED: 1,
    ApplicationStage.ASSESSMENT: 2,
    ApplicationStage.INTERVIEW: 3,
    ApplicationStage.OFFER: 4,
    ApplicationStage.REJECTED: 5,
    ApplicationStage.WITHDRAWN: 6,
}

CATEGORY_TO_STAGE: Final[dict[EmailCategory, ApplicationStage]] = {
    EmailCategory.APPLICATION_SENT: ApplicationStage.APPLIED_CONFIRMED,
    EmailCategory.ASSESSMENT: ApplicationStage.ASSESSMENT,
    EmailCategory.INTERVIEW: ApplicationStage.INTERVIEW,
    EmailCategory.OFFER: ApplicationStage.OFFER,
    EmailCategory.REJECTION: ApplicationStage.REJECTED,
}

# Domínios de plataformas de avaliação técnica confiáveis para Tier 1
_ASSESSMENT_DOMAINS: Final[tuple[str, ...]] = (
    "hackerrank.com",
    "codility.com",
    "codesignal.com",
    "coderpad.io",
    "karat.com",
    "testgorilla.com",
    "qualified.io",
    "mettl.com",
)

# Domínios genéricos que nunca devem ser usados como identificador único de empresa
_GENERIC_EMAIL_DOMAINS: Final[frozenset[str]] = frozenset(
    {
        "gmail.com",
        "googlemail.com",
        "outlook.com",
        "hotmail.com",
        "live.com",
        "yahoo.com",
        "icloud.com",
        "proton.me",
        "protonmail.com",
        "me.com",
        "uol.com.br",
        "bol.com.br",
        "terra.com.br",
        "local.invalid",
        "example.com",
    }
)

_CORP_SUFFIX_RE = re.compile(
    r"\b(?:inc|llc|ltd|ltda|corp|corporation|co|s\.?a\.?|eireli|me|epp|gmbh|plc|"
    r"tecnologia|technology|technologies|tech|software|solutions|labs|group|brasil|brazil)\b",
    re.IGNORECASE,
)

# Âncoras textuais exatas para classificação determinística (Tier 1)
_REJECTION_ANCHORS: Final[tuple[str, ...]] = (
    "decided not to move forward",
    "not be moving forward",
    "will not be moving forward",
    "won't be moving forward",
    "not moving forward with your application",
    "unable to move forward",
    "decided to move forward with other candidates",
    "moving forward with other candidates",
    "pursuing other candidates",
    "proceed with other candidates",
    "will not be proceeding",
    "not to proceed with your application",
    "regret to inform you",
    "position has been filled",
    "application was not successful",
    "unfortunately, we will not",
    "unfortunately we will not",
    "not selected to move forward",
    "não seguiremos com a sua candidatura",
    "não seguiremos com sua candidatura",
    "não seguiremos adiante",
    "não avançaremos com a sua candidatura",
    "não avançaremos com sua candidatura",
    "não daremos continuidade",
    "não dar continuidade",
    "optamos por não avançar",
    "decidimos seguir com outros candidatos",
    "decidimos seguir com outro candidato",
    "seguir com outros perfis",
    "não foi selecionado",
    "não foi selecionada",
    "infelizmente não seguiremos",
    "infelizmente não avançaremos",
    "vaga foi preenchida",
    "encerramos o processo seletivo",
)

_OFFER_ANCHORS: Final[tuple[str, ...]] = (
    "pleased to offer you the position",
    "delighted to offer you the position",
    "formal offer of employment",
    "official job offer",
    "offer letter attached",
    "extend an offer for the",
    "extend a formal offer",
    "proposta formal de trabalho",
    "carta proposta",
    "formalizar nossa proposta",
    "temos o prazer de formalizar a proposta",
    "gostaríamos de fazer uma proposta",
)

_ASSESSMENT_ANCHORS: Final[tuple[str, ...]] = (
    "coding challenge",
    "technical assessment",
    "online assessment",
    "skills assessment",
    "take-home assignment",
    "take-home test",
    "take home test",
    "complete your assessment",
    "hackerrank test",
    "codility test",
    "codesignal assessment",
    "teste técnico",
    "desafio técnico",
    "avaliação técnica",
    "prova técnica",
    "case técnico",
)

_INTERVIEW_ANCHORS: Final[tuple[str, ...]] = (
    "invite you to interview",
    "invite you for an interview",
    "interview invitation",
    "interview confirmation",
    "schedule your interview",
    "schedule an interview",
    "book your interview",
    "select a time for your interview",
    "technical interview scheduled",
    "convite para entrevista",
    "agendar sua entrevista",
    "agendar uma entrevista",
    "entrevista técnica agendada",
    "marcar sua entrevista",
    "próxima etapa: entrevista",
)

_APPLICATION_SENT_ANCHORS: Final[tuple[str, ...]] = (
    "thank you for applying",
    "thanks for applying",
    "we have received your application",
    "we received your application",
    "your application has been received",
    "application has been submitted",
    "application confirmation",
    "successfully applied",
    "recebemos sua candidatura",
    "recebemos a sua candidatura",
    "sua candidatura foi recebida",
    "obrigado por se candidatar",
    "obrigada por se candidatar",
    "agradecemos sua candidatura",
    "agradecemos a sua candidatura",
    "candidatura enviada com sucesso",
    "confirmação de candidatura",
)

_NON_RECRUITMENT_TRANSACTIONAL_ANCHORS: Final[tuple[str, ...]] = (
    "verification code",
    "one-time password",
    "one-time passcode",
    "security code",
    "código de verificação",
    "código de segurança",
    "código de acesso",
    "two-factor authentication",
    "reset your password",
    "redefinir sua senha",
    "receipt for your payment",
    "comprovante de pagamento",
    "nota fiscal eletrônica",
    "fatura fechada",
    "order confirmation",
    "pedido confirmado",
    "new sign-in detected",
    "novo login detectado",
)

_RECRUITMENT_CONTEXT_HINTS: Final[tuple[str, ...]] = (
    "application",
    "candidate",
    "interview",
    "recruiting",
    "recruitment",
    "hiring",
    "position",
    "role",
    "assessment",
    "offer",
    "candidatura",
    "candidato",
    "entrevista",
    "recrutamento",
    "vaga",
    "processo seletivo",
    "proposta",
)


def _utc_now() -> datetime:
    return datetime.now(UTC)


@runtime_checkable
class EmailClassifierLLM(Protocol):
    """Subconjunto mínimo do `LLMClient` necessário para classificação Tier 2."""

    def classify_recruitment_email(
        self,
        *,
        envelope: RawEmailEnvelope,
        thread_context: Sequence[Mapping[str, Any]] = (),
        known_companies: Sequence[str] = (),
    ) -> EmailClassification: ...


@dataclass(frozen=True, slots=True)
class ApplicationResolution:
    """Resultado da reconciliação de um e-mail com uma candidatura local ou externa."""

    application_key: str | None
    job_slug: str | None
    matched_via: str


@dataclass(frozen=True, slots=True)
class RebaseSyncReport:
    """Resumo da sincronização opcional de etapas reconciliadas com o Rebase Jobs."""

    synced_jobs: int
    synced_classifications: int
    skipped_unmatched: int
    skipped_needs_review: int
    updated_slugs: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class SyncInboxReport:
    """Resumo auditável de uma execução de `sync_inbox`."""

    folders_scanned: tuple[str, ...]
    messages_fetched: int
    messages_inserted: int
    messages_duplicate: int
    classified_deterministic: int
    classified_llm: int
    needs_review_count: int
    stages_projected: int
    dry_run: bool
    preview_events: tuple[dict[str, Any], ...] = ()
    rebase_synced_jobs: int = 0


@dataclass(frozen=True, slots=True)
class ReplayReport:
    """Resumo auditável de uma execução de `replay_projections` / `inbox_replay`."""

    messages_processed: int
    reclassified_count: int
    reconciled_count: int
    jobs_projected: int
    state_sha256: str


# ---------------------------------------------------------------------------
# Utilitários de normalização e grounding
# ---------------------------------------------------------------------------


def _fold_text(text: str) -> str:
    """Normaliza acentos, caixa e espaços múltiplos para comparações determinísticas."""
    decomposed = unicodedata.normalize("NFKD", text)
    no_marks = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    return re.sub(r"\s+", " ", no_marks).strip().lower()


def _normalize_company_name(raw: str | None) -> str:
    if not raw:
        return ""
    folded = _fold_text(raw)
    cleaned = re.sub(r"[^a-z0-9\s]", " ", folded)
    cleaned = _CORP_SUFFIX_RE.sub(" ", cleaned)
    return re.sub(r"\s+", " ", cleaned).strip()


def _normalize_slug_token(raw: str | None) -> str:
    if not raw:
        return ""
    folded = _fold_text(raw)
    return re.sub(r"[^a-z0-9]+", "-", folded).strip("-")


def _extract_email_domain(addr: str | None) -> str | None:
    if not addr:
        return None
    _, parsed = parseaddr(addr)
    target = (parsed or addr).strip().strip("<>").lower()
    if "@" not in target:
        return None
    return target.rsplit("@", 1)[1].strip().rstrip(".") or None


def _domain_matches_any(domain: str | None, patterns: Sequence[str]) -> bool:
    if not domain:
        return False
    lowered = domain.lower().rstrip(".")
    for pat in patterns:
        clean = pat.strip().lower().rstrip(".")
        if clean and (lowered == clean or lowered.endswith(f".{clean}")):
            return True
    return False


def _is_ats_envelope(envelope: RawEmailEnvelope, config: EmailConfig) -> bool:
    domains = (
        envelope.dkim_domain,
        _extract_email_domain(envelope.sender),
        _extract_email_domain(envelope.return_path),
    )
    return any(_domain_matches_any(dom, config.ats_domains) for dom in domains)


def _is_assessment_platform_envelope(envelope: RawEmailEnvelope) -> bool:
    domains = (
        envelope.dkim_domain,
        _extract_email_domain(envelope.sender),
        _extract_email_domain(envelope.return_path),
    )
    return any(_domain_matches_any(dom, _ASSESSMENT_DOMAINS) for dom in domains)


def _find_anchor_quote(text: str, anchors: Sequence[str]) -> str | None:
    """Procura a primeira âncora exata (case/whitespace-insensitive) e retorna trecho literal."""
    if not text:
        return None
    lowered = text.lower()
    for anchor in anchors:
        idx = lowered.find(anchor.lower())
        if idx != -1:
            start = max(0, text.rfind("\n", 0, idx) + 1)
            end = text.find("\n", idx + len(anchor))
            if end == -1:
                end = len(text)
            snippet = text[start:end].strip()
            if len(snippet) > 220:
                window_start = max(start, idx - 40)
                window_end = min(end, idx + len(anchor) + 80)
                snippet = text[window_start:window_end].strip()
            return snippet or text[idx : idx + len(anchor)]
    return None


def _extract_company_and_role_hints(
    envelope: RawEmailEnvelope,
    config: EmailConfig,
) -> tuple[str | None, str | None]:
    """Extrai empresa e cargo por heurística leve de assunto/remetente para Tier 1."""
    company: str | None = None
    role: str | None = None
    subject = envelope.subject.strip()

    # Ex.: "Thank you for applying for Senior Backend Engineer at Acme"
    m_for_at = re.search(
        r"\b(?:for|para)\s+(?:the\s+|a\s+vaga\s+de\s+)?([^|\-\n]{3,80}?)\s+"
        r"(?:at|with|@|na|no|em)\s+([A-Z][\w.&'\- ]{1,50})",
        subject,
        re.IGNORECASE,
    )
    if m_for_at:
        role = m_for_at.group(1).strip(" -:|")
        company = m_for_at.group(2).strip(" -:|.!?,")

    # Ex.: "Thank you for applying to Acme" / "Recebemos sua candidatura na Acme"
    if not company:
        m_to = re.search(
            r"\b(?:applying to|application to|application at|interview with|candidatura na|"
            r"candidatura no|candidatura em|candidatar na|candidatar à)\s+"
            r"([A-Z][\w.&'\- ]{1,50})",
            subject,
            re.IGNORECASE,
        )
        if m_to:
            company = m_to.group(1).strip(" -:|.!?,")

    # Ex.: "Acme - Senior Backend Engineer" ou "Interview Invitation - Senior Backend Engineer"
    if not role and " - " in subject:
        left, right = subject.split(" - ", 1)
        left_low = left.lower()
        if any(
            kw in left_low
            for kw in ("interview", "entrevista", "assessment", "teste", "offer", "application")
        ):
            role = right.strip(" -:|")[:100] or None

    # Fallback de empresa pelo sender_name (removendo sufixos de recrutamento)
    if not company and envelope.sender_name:
        cleaned_name = re.sub(
            r"\b(?:recruiting|recruitment|careers|talent|hiring|jobs|team|hr|people|via\s+\w+)\b",
            "",
            envelope.sender_name,
            flags=re.IGNORECASE,
        ).strip(" -|@:,")
        if cleaned_name and cleaned_name.lower() not in {"no-reply", "noreply", "donotreply"}:
            company = cleaned_name

    # Fallback de empresa pelo domínio corporativo do remetente ou organizador do .ics
    if not company:
        candidate_domains: list[str | None] = [_extract_email_domain(envelope.sender)]
        for inv in envelope.calendar_invites:
            candidate_domains.append(_extract_email_domain(inv.organizer))
        for dom in candidate_domains:
            if (
                dom
                and dom not in _GENERIC_EMAIL_DOMAINS
                and not _domain_matches_any(dom, config.ats_domains)
                and not _domain_matches_any(dom, _ASSESSMENT_DOMAINS)
            ):
                root_label = dom.split(".")[0]
                if len(root_label) >= 2:
                    company = root_label.capitalize()
                    break

    return company, role


def _searchable_sanitized_corpus(envelope: RawEmailEnvelope) -> str:
    parts = [envelope.subject, envelope.body_sanitized]
    for inv in envelope.calendar_invites:
        if inv.summary:
            parts.append(inv.summary)
        if inv.method:
            parts.append(f"METHOD:{inv.method}")
        if inv.status:
            parts.append(f"STATUS:{inv.status}")
    return "\n".join(part for part in parts if part)


def verify_evidence_quote(quote: str, envelope: RawEmailEnvelope) -> bool:
    """Verifica se `evidence_quote` existe literalmente no conteúdo sanitizado do e-mail."""
    normalized_quote = re.sub(r"\s+", " ", quote).strip().lower()
    if len(normalized_quote) < MIN_EVIDENCE_QUOTE_CHARS:
        return False
    corpus = re.sub(r"\s+", " ", _searchable_sanitized_corpus(envelope)).strip().lower()
    return normalized_quote in corpus


# ---------------------------------------------------------------------------
# Tier 1 (Determinístico — 0 tokens) e Tier 2 (LLM + Grounding Fail-Closed)
# ---------------------------------------------------------------------------


def classify_deterministic(
    envelope: RawEmailEnvelope,
    config: EmailConfig,
    *,
    version_suffix: str | None = None,
) -> EmailClassification | None:
    """Tier 1 determinístico (0 tokens): ruído em massa, `.ics` e templates inequívocos de ATS."""
    version = (
        f"{DETERMINISTIC_CLASSIFIER_VERSION}-{version_suffix}"
        if version_suffix
        else DETERMINISTIC_CLASSIFIER_VERSION
    )

    # 1. Filtro determinístico de ruído em massa (job boards, digests, newsletters)
    bulk_reason = detect_bulk_noise(envelope, config)
    if bulk_reason is not None:
        return EmailClassification(
            category=EmailCategory.NOT_RECRUITMENT,
            classifier_source="deterministic",
            classifier_version=version,
            evidence_quote=bulk_reason,
            confidence=0.99,
        )

    is_ats = _is_ats_envelope(envelope, config)
    is_assessment_plat = _is_assessment_platform_envelope(envelope)
    combined_text = f"{envelope.subject}\n{envelope.body_sanitized}".strip()
    combined_lower = combined_text.lower()

    # 2. Convites de calendário `text/calendar` (.ics)
    if envelope.calendar_invites:
        company, role = _extract_company_and_role_hints(envelope, config)
        for inv in envelope.calendar_invites:
            if inv.method == "CANCEL" or inv.status == "CANCELLED":
                quote = inv.summary or "METHOD:CANCEL"
                return EmailClassification(
                    category=EmailCategory.OTHER_UPDATE,
                    classifier_source="deterministic",
                    classifier_version=version,
                    evidence_quote=quote,
                    confidence=0.98,
                    company=company,
                    role=role,
                    event_date=inv.dtstart,
                    next_step="Evento/entrevista cancelado",
                )
        for inv in envelope.calendar_invites:
            if inv.method == "REQUEST" or (inv.method is None and inv.dtstart):
                quote = inv.summary or "METHOD:REQUEST"
                return EmailClassification(
                    category=EmailCategory.INTERVIEW,
                    classifier_source="deterministic",
                    classifier_version=version,
                    evidence_quote=quote,
                    confidence=0.98,
                    company=company,
                    role=role or inv.summary,
                    event_date=inv.dtstart,
                    next_step="Confirmar presença na entrevista",
                )

    # 3. Ruído transacional inequívoco não-recrutamento (OTPs, faturas, login alerts) fora de ATS
    has_recruitment_hint = any(hint in combined_lower for hint in _RECRUITMENT_CONTEXT_HINTS)
    if not is_ats and not is_assessment_plat and not has_recruitment_hint:
        tx_quote = _find_anchor_quote(combined_text, _NON_RECRUITMENT_TRANSACTIONAL_ANCHORS)
        if tx_quote is not None:
            return EmailClassification(
                category=EmailCategory.NOT_RECRUITMENT,
                classifier_source="deterministic",
                classifier_version=version,
                evidence_quote=tx_quote,
                confidence=0.96,
            )

    # 4. Templates inequívocos de ATS / plataformas de avaliação técnica + âncoras exatas
    if is_ats or is_assessment_plat:
        company, role = _extract_company_and_role_hints(envelope, config)

        # Ordem de especificidade: REJECTION > OFFER > ASSESSMENT > INTERVIEW > APPLICATION_SENT
        if (quote := _find_anchor_quote(combined_text, _REJECTION_ANCHORS)) is not None:
            return EmailClassification(
                category=EmailCategory.REJECTION,
                classifier_source="deterministic",
                classifier_version=version,
                evidence_quote=quote,
                confidence=0.96,
                company=company,
                role=role,
            )

        if (quote := _find_anchor_quote(combined_text, _OFFER_ANCHORS)) is not None:
            return EmailClassification(
                category=EmailCategory.OFFER,
                classifier_source="deterministic",
                classifier_version=version,
                evidence_quote=quote,
                confidence=0.96,
                company=company,
                role=role,
            )

        if (quote := _find_anchor_quote(combined_text, _ASSESSMENT_ANCHORS)) is not None:
            return EmailClassification(
                category=EmailCategory.ASSESSMENT,
                classifier_source="deterministic",
                classifier_version=version,
                evidence_quote=quote,
                confidence=0.95,
                company=company,
                role=role,
            )

        if (quote := _find_anchor_quote(combined_text, _INTERVIEW_ANCHORS)) is not None:
            return EmailClassification(
                category=EmailCategory.INTERVIEW,
                classifier_source="deterministic",
                classifier_version=version,
                evidence_quote=quote,
                confidence=0.95,
                company=company,
                role=role,
            )

        if (quote := _find_anchor_quote(combined_text, _APPLICATION_SENT_ANCHORS)) is not None:
            return EmailClassification(
                category=EmailCategory.APPLICATION_SENT,
                classifier_source="deterministic",
                classifier_version=version,
                evidence_quote=quote,
                confidence=0.96,
                company=company,
                role=role,
            )

    # Cauda ambígua -> encaminha para Tier 2 (LLM)
    return None


def classify_envelope(
    envelope: RawEmailEnvelope,
    *,
    config: EmailConfig,
    llm_client: EmailClassifierLLM | None = None,
    thread_context: Sequence[Mapping[str, Any]] = (),
    known_companies: Sequence[str] = (),
    version_suffix: str | None = None,
) -> EmailClassification:
    """Executa Tier 1 determinístico e, apenas na cauda ambígua, Tier 2 LLM fail-closed."""
    tier1 = classify_deterministic(envelope, config, version_suffix=version_suffix)
    if tier1 is not None:
        return tier1

    if llm_client is None:
        version = (
            f"{DETERMINISTIC_CLASSIFIER_VERSION}-{version_suffix}"
            if version_suffix
            else DETERMINISTIC_CLASSIFIER_VERSION
        )
        return EmailClassification(
            category=EmailCategory.OTHER_UPDATE,
            classifier_source="deterministic",
            classifier_version=version,
            evidence_quote=envelope.subject[:180],
            confidence=0.0,
            needs_review=True,
        )

    raw_llm = llm_client.classify_recruitment_email(
        envelope=envelope,
        thread_context=thread_context,
        known_companies=known_companies,
    )
    classifier_version = (
        f"{raw_llm.classifier_version}-{version_suffix}"
        if version_suffix
        else raw_llm.classifier_version
    )

    # Grounding fail-closed: toda classificação LLM de recrutamento exige quote literal verificada
    needs_review = raw_llm.needs_review
    if raw_llm.confidence < config.min_confidence:
        needs_review = True
    if raw_llm.category != EmailCategory.NOT_RECRUITMENT:
        if not verify_evidence_quote(raw_llm.evidence_quote, envelope):
            needs_review = True

    return EmailClassification(
        category=raw_llm.category,
        classifier_source="llm",
        classifier_version=classifier_version,
        evidence_quote=raw_llm.evidence_quote,
        confidence=raw_llm.confidence,
        company=raw_llm.company,
        role=raw_llm.role,
        event_date=raw_llm.event_date,
        next_step=raw_llm.next_step,
        needs_review=needs_review,
        prompt_sha256=raw_llm.prompt_sha256,
        application_key=raw_llm.application_key,
        job_slug=raw_llm.job_slug,
    )


# ---------------------------------------------------------------------------
# Reconciliador por Thread (`resolve_application`)
# ---------------------------------------------------------------------------


def _extract_url_host_and_board(apply_url: str) -> tuple[str | None, str | None]:
    if not apply_url:
        return None, None
    try:
        parsed = urlsplit(apply_url.strip())
    except ValueError:
        return None, None
    host = (parsed.hostname or "").lower().rstrip(".") or None
    path_parts = [seg.lower() for seg in parsed.path.split("/") if seg.strip()]
    board_slug = path_parts[0] if path_parts else None
    return host, board_slug


def _token_overlap_score(left: str | None, right: str | None) -> float:
    if not left or not right:
        return 0.0
    left_tokens = {tok for tok in re.findall(r"[a-z0-9]+", _fold_text(left)) if len(tok) >= 2}
    right_tokens = {tok for tok in re.findall(r"[a-z0-9]+", _fold_text(right)) if len(tok) >= 2}
    if not left_tokens or not right_tokens:
        return 0.0
    return len(left_tokens & right_tokens) / max(len(left_tokens), len(right_tokens))


def _corporate_domains_from_envelope(
    envelope: RawEmailEnvelope,
    config: EmailConfig,
) -> set[str]:
    domains: set[str] = set()
    candidates = [
        envelope.dkim_domain,
        _extract_email_domain(envelope.sender),
        _extract_email_domain(envelope.return_path),
        *(_extract_email_domain(inv.organizer) for inv in envelope.calendar_invites),
    ]
    for dom in candidates:
        if (
            dom
            and dom not in _GENERIC_EMAIL_DOMAINS
            and not _domain_matches_any(dom, config.ats_domains)
            and not _domain_matches_any(dom, _ASSESSMENT_DOMAINS)
        ):
            domains.add(dom.lower().rstrip("."))
    return domains


def _canonical_app_key_for_slug(
    slug: str,
    jobs_by_slug: Mapping[str, JobRecord] | None = None,
) -> str:
    job = jobs_by_slug.get(slug) if jobs_by_slug is not None else None
    if job is not None and (job.source == "rebase_external" or job.external_id):
        return canonical_external_application_key(job.external_id or job.slug)
    if slug.lower().startswith("ext-"):
        try:
            validate_uuid4(slug[4:])
            return canonical_external_application_key(slug)
        except ValueError:
            pass
    return f"job:{slug}"


def resolve_application(
    envelope: RawEmailEnvelope,
    classification: EmailClassification | EmailClassificationRecord,
    *,
    jobs: Sequence[JobRecord],
    config: EmailConfig | None = None,
    repo: JobRepository | None = None,
    external_jobs: Sequence[Mapping[str, Any]] = (),
    thread_resolved_slugs: Mapping[str, str] | None = None,
    thread_resolved_keys: Mapping[str, str] | None = None,
) -> ApplicationResolution:
    """Reconcilia um e-mail com `job_slug` / `application_key` único por candidatura."""
    if classification.category == EmailCategory.NOT_RECRUITMENT:
        return ApplicationResolution(None, None, "not_recruitment")

    effective_config = config or EmailConfig()
    jobs_by_slug = {job.slug: job for job in jobs}

    # 1. Herança direta da thread (`thread_root_id`)
    if thread_resolved_slugs and envelope.thread_root_id in thread_resolved_slugs:
        slug = thread_resolved_slugs[envelope.thread_root_id]
        return ApplicationResolution(
            _canonical_app_key_for_slug(slug, jobs_by_slug),
            slug,
            "thread_inherited",
        )

    if repo is not None:
        persisted_slug = repo.find_job_slug_for_thread(envelope.thread_root_id)
        if persisted_slug is not None:
            return ApplicationResolution(
                _canonical_app_key_for_slug(persisted_slug, jobs_by_slug),
                persisted_slug,
                "thread_db",
            )

    # 2. Cruzamento com vagas em `jobs.db` (domínio de `apply_url` + empresa + título)
    corp_domains = _corporate_domains_from_envelope(envelope, effective_config)
    norm_cls_company = _normalize_company_name(classification.company)
    role_hint = classification.role or envelope.subject

    best_job: JobRecord | None = None
    best_score: tuple[int, float, int, str] = (0, 0.0, 0, "")

    status_rank = {"APPLIED": 3, "READY_TO_APPLY": 2, "NEW": 1}

    for job in jobs:
        url_host, board_slug = _extract_url_host_and_board(job.apply_url)
        norm_job_company = _normalize_company_name(job.company)
        match_tier = 0

        # 2a. Match por domínio corporativo em `apply_url`
        if url_host and corp_domains:
            for dom in corp_domains:
                if url_host == dom or url_host.endswith(f".{dom}") or dom.endswith(f".{url_host}"):
                    match_tier = max(match_tier, 3)
                else:
                    dom_root = dom.split(".")[0]
                    if board_slug and len(dom_root) >= 3 and board_slug == dom_root:
                        match_tier = max(match_tier, 3)

        # 2b. Match por nome normalizado da empresa
        if norm_cls_company and norm_job_company:
            if norm_cls_company == norm_job_company:
                match_tier = max(match_tier, 2)
            elif (
                len(norm_cls_company) >= 4
                and len(norm_job_company) >= 4
                and (norm_cls_company in norm_job_company or norm_job_company in norm_cls_company)
            ):
                match_tier = max(match_tier, 2)

        # 2c. Match do board_slug da URL de ATS com a empresa classificada
        if match_tier == 0 and board_slug and norm_cls_company:
            if _normalize_slug_token(norm_cls_company) == board_slug:
                match_tier = 2

        if match_tier == 0:
            continue

        title_score = _token_overlap_score(role_hint, job.title)
        rank_tuple = (
            match_tier,
            title_score,
            status_rank.get(job.status.value, 0),
            job.slug,
        )
        if best_job is None or rank_tuple[:3] > best_score[:3] or (
            rank_tuple[:3] == best_score[:3] and job.slug < best_job.slug
        ):
            best_job = job
            best_score = rank_tuple

    if best_job is not None:
        return ApplicationResolution(
            _canonical_app_key_for_slug(best_job.slug, jobs_by_slug),
            best_job.slug,
            "jobs_db",
        )

    # 3. Cruzamento com vagas externas (`GET /api/v1/eu/externas`)
    best_ext_key: str | None = None
    best_ext_slug: str | None = None
    best_ext_score: tuple[int, float, str] = (0, 0.0, "")

    for idx, ext in enumerate(external_jobs):
        ext_company = str(ext.get("empresa") or ext.get("company") or "")
        ext_title = str(ext.get("titulo") or ext.get("title") or ext.get("cargo") or "")
        ext_url = str(ext.get("link") or ext.get("url") or ext.get("apply_url") or "")
        ext_id = str(ext.get("id") or ext.get("slug") or f"idx-{idx}")

        url_host, board_slug = _extract_url_host_and_board(ext_url)
        norm_ext_company = _normalize_company_name(ext_company)
        match_tier = 0

        if url_host and corp_domains:
            for dom in corp_domains:
                if url_host == dom or url_host.endswith(f".{dom}"):
                    match_tier = max(match_tier, 3)
                elif board_slug and board_slug == dom.split(".")[0]:
                    match_tier = max(match_tier, 3)

        if norm_cls_company and norm_ext_company and norm_cls_company == norm_ext_company:
            match_tier = max(match_tier, 2)

        if match_tier == 0:
            continue

        title_score = _token_overlap_score(role_hint, ext_title)
        cand_key = canonical_external_application_key(ext_id)
        cand_slug: str | None = None
        if cand_key.startswith("ext:"):
            candidate_local_slug = f"ext-{cand_key[4:]}"
            if candidate_local_slug in jobs_by_slug:
                cand_slug = candidate_local_slug
        cand_score = (match_tier, title_score, cand_key)
        if best_ext_key is None or cand_score[:2] > best_ext_score[:2] or (
            cand_score[:2] == best_ext_score[:2] and cand_key < best_ext_key
        ):
            best_ext_key = cand_key
            best_ext_slug = cand_slug
            best_ext_score = cand_score

    if best_ext_key is not None:
        return ApplicationResolution(best_ext_key, best_ext_slug, "external_jobs")

    # 4. Herança de `application_key` da thread ou chave determinística fallback
    if thread_resolved_keys and envelope.thread_root_id in thread_resolved_keys:
        return ApplicationResolution(
            thread_resolved_keys[envelope.thread_root_id],
            None,
            "thread_key_inherited",
        )

    if norm_cls_company:
        role_slug = _normalize_slug_token(classification.role)
        comp_slug = _normalize_slug_token(norm_cls_company)
        if role_slug:
            return ApplicationResolution(f"unmatched:{comp_slug}:{role_slug}", None, "unmatched")
        return ApplicationResolution(
            f"unmatched:{comp_slug}:{_normalize_slug_token(envelope.thread_root_id)[:24]}",
            None,
            "unmatched",
        )

    return ApplicationResolution(
        f"thread:{envelope.thread_root_id}",
        None,
        "thread_fallback",
    )


# ---------------------------------------------------------------------------
# Projetor Comutativo (`replay_projections`), `sync_inbox` e `inbox_replay`
# ---------------------------------------------------------------------------


def compute_projection_state_sha256(repo: JobRepository) -> str:
    """Computa hash SHA-256 determinístico do estado projetado (`jobs.stage` + reconciliações)."""
    jobs_state = [
        {
            "slug": job.slug,
            "status": job.status.value,
            "stage": job.stage.value if job.stage is not None else None,
            "stage_updated_at": job.stage_updated_at,
        }
        for job in repo.list_jobs()
    ]
    cls_state = [
        {
            "message_id": cls.message_id,
            "category": cls.category.value,
            "application_key": cls.application_key,
            "job_slug": cls.job_slug,
            "needs_review": cls.needs_review,
        }
        for cls in sorted(
            repo.list_email_classifications(latest_only=True),
            key=lambda c: c.message_id,
        )
    ]
    canonical = json.dumps(
        {"jobs": jobs_state, "classifications": cls_state},
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _build_thread_context(
    thread_messages: Sequence[EmailMessageRecord],
    classifications_by_mid: Mapping[str, EmailClassificationRecord],
    *,
    exclude_message_id: str,
) -> list[dict[str, Any]]:
    ctx: list[dict[str, Any]] = []
    for msg in thread_messages:
        if msg.message_id == exclude_message_id:
            continue
        cls = classifications_by_mid.get(msg.message_id)
        env = msg.parse_envelope()
        entry: dict[str, Any] = {
            "received_at": msg.received_at,
            "sender": msg.sender,
            "subject": scrub_pii(msg.subject),
            "snippet": scrub_pii(env.body_sanitized[:300]),
        }
        if cls is not None:
            entry["category"] = cls.category.value
            if cls.company:
                entry["company"] = cls.company
            if cls.role:
                entry["role"] = cls.role
        ctx.append(entry)
    return ctx


def replay_projections(
    repo: JobRepository,
    *,
    config: EmailConfig | None = None,
    external_jobs: Sequence[Mapping[str, Any]] = (),
) -> ReplayReport:
    """Recalcula reconciliação por thread e projeções `jobs.stage` puramente do Event Store.

    Propriedade matemática: invariante à ordem de ingestão das mensagens e idempotente.
    """
    effective_config = config or EmailConfig()
    jobs = repo.list_jobs()
    jobs_by_slug = {job.slug: job for job in jobs}
    messages = repo.list_email_messages()
    envelopes_by_mid = {m.message_id: m.parse_envelope() for m in messages}
    latest_cls = repo.list_email_classifications(latest_only=True)

    # Agrupa classificações válidas por thread_root_id em ordem determinística por message_id
    by_thread: dict[str, list[EmailClassificationRecord]] = {}
    for cls in latest_cls:
        env = envelopes_by_mid.get(cls.message_id)
        if env is None:
            continue
        by_thread.setdefault(env.thread_root_id, []).append(cls)

    reconciled_count = 0
    # 1. Reconciliação determinística por thread (independente da ordem de chegada!)
    effective_links: dict[int, tuple[str | None, str | None]] = {}

    for thread_root in sorted(by_thread):
        thread_items = sorted(
            by_thread[thread_root],
            key=lambda c: (envelopes_by_mid[c.message_id].received_at, c.message_id),
        )
        # Primeiro passo: descobre se alguma mensagem válida da thread resolve um job_slug / ext key
        thread_slug: str | None = None
        thread_key: str | None = None

        candidates_slug: list[str] = []
        candidates_key: list[tuple[int, str]] = []

        for cls in thread_items:
            if cls.category == EmailCategory.NOT_RECRUITMENT or cls.needs_review:
                continue
            env = envelopes_by_mid[cls.message_id]
            res = resolve_application(
                env,
                cls,
                jobs=jobs,
                config=effective_config,
                repo=None,
                external_jobs=external_jobs,
            )
            if res.job_slug is not None:
                candidates_slug.append(res.job_slug)
            if res.application_key is not None:
                priority = (
                    0
                    if res.application_key.startswith("job:")
                    else 1
                    if res.application_key.startswith("ext:")
                    else 2
                    if res.application_key.startswith("unmatched:")
                    else 3
                )
                candidates_key.append((priority, res.application_key))

        if candidates_slug:
            # Escolha determinística (maior frequência, empate por ordem lexicográfica do slug)
            slug_counts: dict[str, int] = {}
            for s in candidates_slug:
                slug_counts[s] = slug_counts.get(s, 0) + 1
            thread_slug = min(slug_counts, key=lambda s: (-slug_counts[s], s))
            thread_key = _canonical_app_key_for_slug(thread_slug, jobs_by_slug)
        elif candidates_key:
            candidates_key.sort(key=lambda pair: (pair[0], pair[1]))
            thread_key = candidates_key[0][1]

        # Segundo passo: propaga vínculo canônico para todas as mensagens de recrutamento da thread
        for cls in thread_items:
            if cls.category == EmailCategory.NOT_RECRUITMENT:
                target_key, target_slug = None, None
            elif thread_slug is not None:
                target_key, target_slug = (
                    _canonical_app_key_for_slug(thread_slug, jobs_by_slug),
                    thread_slug,
                )
            elif thread_key is not None:
                target_key, target_slug = thread_key, None
            else:
                env = envelopes_by_mid[cls.message_id]
                res = resolve_application(
                    env,
                    cls,
                    jobs=jobs,
                    config=effective_config,
                    repo=None,
                    external_jobs=external_jobs,
                )
                target_key, target_slug = res.application_key, res.job_slug

            effective_links[cls.id] = (target_key, target_slug)
            if cls.application_key != target_key or cls.job_slug != target_slug:
                repo.update_classification_reconciliation(
                    cls.id,
                    application_key=target_key,
                    job_slug=target_slug,
                )
                reconciled_count += 1

    # 2. Projeção comutativa de `jobs.stage` apenas com classificações `needs_review == False`
    projections: dict[str, tuple[ApplicationStage, str, bool]] = {}

    for cls in latest_cls:
        if cls.needs_review:
            continue
        stage = CATEGORY_TO_STAGE.get(cls.category)
        if stage is None:
            continue
        _, job_slug = effective_links.get(cls.id, (cls.application_key, cls.job_slug))
        if not job_slug:
            continue
        env = envelopes_by_mid.get(cls.message_id)
        event_ts = env.received_at if env is not None else cls.created_at

        existing = projections.get(job_slug)
        if existing is None:
            projections[job_slug] = (stage, event_ts, True)
        else:
            prev_stage, prev_ts, _ = existing
            prev_rank = STAGE_PRECEDENCE[prev_stage]
            new_rank = STAGE_PRECEDENCE[stage]
            if new_rank > prev_rank:
                projections[job_slug] = (stage, event_ts, True)
            elif new_rank == prev_rank and event_ts > prev_ts:
                projections[job_slug] = (stage, event_ts, True)

    projected_jobs = repo.apply_stage_projections(projections)
    state_sha256 = compute_projection_state_sha256(repo)

    return ReplayReport(
        messages_processed=len(messages),
        reclassified_count=0,
        reconciled_count=reconciled_count,
        jobs_projected=len(projected_jobs),
        state_sha256=state_sha256,
    )


def sync_events_to_rebase(
    repo: JobRepository,
    rebase_client: RebaseClient,
    *,
    dry_run: bool = False,
) -> RebaseSyncReport:
    """Sincroniza eventos reconciliados (`needs_review == 0`) com `PUT /api/v1/eu/vagas/{slug}`.

    Deve ser acionado **exclusivamente** quando `--sync-rebase` for informado.
    Mapeamento: `ASSESSMENT`/`INTERVIEW` -> `processo`, `OFFER` -> `oferta`,
    `REJECTION` -> `encerrada`.
    """
    latest = repo.list_email_classifications(latest_only=True)
    skipped_unmatched = 0
    skipped_needs_review = 0

    grouped: dict[str, list[EmailClassificationRecord]] = {}
    for cls in latest:
        if cls.synced_remote:
            continue
        if cls.category not in CATEGORY_TO_REBASE_STAGE:
            continue
        if cls.needs_review:
            skipped_needs_review += 1
            continue
        if not cls.job_slug:
            skipped_unmatched += 1
            continue
        grouped.setdefault(cls.job_slug, []).append(cls)

    synced_jobs = 0
    synced_classifications = 0
    updated_slugs: list[str] = []

    for slug in sorted(grouped):
        records = grouped[slug]
        # Seleciona o evento de maior precedência de etapa para evitar regressão no Rebase
        winning = max(
            records,
            key=lambda rec: (
                STAGE_PRECEDENCE[CATEGORY_TO_STAGE[rec.category]],
                rec.id,
            ),
        )
        remote_etapa = CATEGORY_TO_REBASE_STAGE[winning.category]
        nota = f"[ff-jobs email] {winning.category.value}: {winning.evidence_quote[:180]}".strip()

        if not dry_run:
            job_rec = repo.get_job(slug)
            if job_rec is not None and job_rec.source == "rebase_external" and job_rec.external_id:
                raw_prazo = winning.event_date[:10] if winning.event_date else None
                valid_prazo = (
                    raw_prazo
                    if raw_prazo and re.fullmatch(r"\d{4}-\d{2}-\d{2}", raw_prazo)
                    else None
                )
                ext_payload = ExternalJobUpsertPayload(
                    etapa=remote_etapa,  # type: ignore[arg-type]
                    nota_no_historico=nota,
                    proximo_passo=(
                        winning.next_step[:MAX_PROXIMO_PASSO_CHARS]
                        if winning.next_step and winning.next_step.strip()
                        else None
                    ),
                    prazo=valid_prazo,
                )
                rebase_client.upsert_external_job(job_rec.external_id, ext_payload)
            else:
                rebase_client.update_job_stage(
                    slug=slug,
                    etapa=remote_etapa,
                    nota=nota,
                    proximo_passo=winning.next_step,
                    prazo=winning.event_date[:10] if winning.event_date else None,
                )
            for rec in records:
                repo.mark_classification_synced_remote(rec.id)
                synced_classifications += 1
        else:
            synced_classifications += len(records)

        synced_jobs += 1
        updated_slugs.append(slug)

    return RebaseSyncReport(
        synced_jobs=synced_jobs,
        synced_classifications=synced_classifications,
        skipped_unmatched=skipped_unmatched,
        skipped_needs_review=skipped_needs_review,
        updated_slugs=tuple(updated_slugs),
    )


def sync_inbox(
    repo: JobRepository,
    provider: EmailProvider,
    config: EmailConfig,
    *,
    llm_client: EmailClassifierLLM | None = None,
    since_days: int | None = None,
    limit: int | None = None,
    dry_run: bool = False,
    sync_rebase: bool = False,
    rebase_client: RebaseClient | None = None,
    external_jobs: Sequence[Mapping[str, Any]] = (),
    clock: Callable[[], datetime] = _utc_now,
) -> SyncInboxReport:
    """Sincroniza caixas IMAP (read-only), classifica (Tier 1/2), reconcilia e projeta etapas."""
    effective_since = since_days if since_days is not None else config.default_since_days
    jobs = repo.list_jobs()
    known_companies = sorted(
        {
            *(j.company for j in jobs if j.company.strip()),
            *(
                str(ext.get("empresa") or ext.get("company") or "").strip()
                for ext in external_jobs
                if str(ext.get("empresa") or ext.get("company") or "").strip()
            ),
        }
    )

    messages_fetched = 0
    messages_inserted = 0
    messages_duplicate = 0
    classified_deterministic = 0
    classified_llm = 0
    needs_review_count = 0
    preview_events: list[dict[str, Any]] = []

    known_roots: dict[str, str] = {}

    for folder in config.folders:
        sync_state = repo.get_email_sync_state(folder)
        batch = provider.fetch_folder(
            folder,
            uidvalidity=sync_state.uidvalidity if sync_state is not None else None,
            last_uid=sync_state.last_uid if sync_state is not None else 0,
            since_days=effective_since,
            limit=limit,
        )
        messages_fetched += len(batch.messages)

        for raw_item in batch.messages:
            envelope = parse_raw_email(
                raw_item.raw_bytes,
                uid=raw_item.uid,
                folder=raw_item.folder,
                repo=repo,
                known_roots=known_roots,
                clock=clock,
            )
            known_roots[envelope.message_id] = envelope.thread_root_id

            existing_msg = repo.get_email_message(envelope.message_id)
            if existing_msg is not None:
                messages_duplicate += 1
                # Se já foi classificada, pula sem gastar tokens
                if repo.list_email_classifications(message_id=envelope.message_id, limit=1):
                    continue
            else:
                messages_inserted += 1
                if not dry_run:
                    repo.append_email_message(envelope)

            # Monta contexto da thread já persistida no banco
            thread_msgs = repo.list_email_messages(thread_root_id=envelope.thread_root_id)
            cls_map = {
                c.message_id: c
                for c in repo.list_email_classifications(latest_only=True)
                if any(tm.message_id == c.message_id for tm in thread_msgs)
            }
            thread_context = _build_thread_context(
                thread_msgs,
                cls_map,
                exclude_message_id=envelope.message_id,
            )

            classification = classify_envelope(
                envelope,
                config=config,
                llm_client=llm_client,
                thread_context=thread_context,
                known_companies=known_companies,
            )

            if classification.classifier_source == "deterministic":
                classified_deterministic += 1
            else:
                classified_llm += 1
            if classification.needs_review:
                needs_review_count += 1

            resolution = resolve_application(
                envelope,
                classification,
                jobs=jobs,
                config=config,
                repo=repo,
                external_jobs=external_jobs,
            )

            preview_events.append(
                {
                    "message_id": envelope.message_id,
                    "thread_root_id": envelope.thread_root_id,
                    "subject": envelope.subject,
                    "category": classification.category.value,
                    "classifier_source": classification.classifier_source,
                    "confidence": classification.confidence,
                    "company": classification.company,
                    "role": classification.role,
                    "job_slug": resolution.job_slug,
                    "application_key": resolution.application_key,
                    "needs_review": classification.needs_review,
                }
            )

            if not dry_run:
                repo.record_email_classification(
                    envelope.message_id,
                    classification,
                    application_key=resolution.application_key,
                    job_slug=resolution.job_slug,
                    needs_review=classification.needs_review,
                )

        if not dry_run and (batch.uidvalidity is not None or batch.highest_uid > 0):
            repo.upsert_email_sync_state(folder, batch.uidvalidity, batch.highest_uid)

    stages_projected = 0
    rebase_synced_jobs = 0
    if not dry_run:
        replay_report = replay_projections(repo, config=config, external_jobs=external_jobs)
        stages_projected = replay_report.jobs_projected
        if sync_rebase and rebase_client is not None:
            rebase_report = sync_events_to_rebase(repo, rebase_client, dry_run=False)
            rebase_synced_jobs = rebase_report.synced_jobs

    return SyncInboxReport(
        folders_scanned=tuple(config.folders),
        messages_fetched=messages_fetched,
        messages_inserted=messages_inserted,
        messages_duplicate=messages_duplicate,
        classified_deterministic=classified_deterministic,
        classified_llm=classified_llm,
        needs_review_count=needs_review_count,
        stages_projected=stages_projected,
        dry_run=dry_run,
        preview_events=tuple(preview_events),
        rebase_synced_jobs=rebase_synced_jobs,
    )


def inbox_replay(
    repo: JobRepository,
    config: EmailConfig,
    *,
    llm_client: EmailClassifierLLM | None = None,
    reclassify: bool = False,
    version_suffix: str | None = None,
    external_jobs: Sequence[Mapping[str, Any]] = (),
) -> ReplayReport:
    """Reexecuta projeções (`replay_projections`) e opcionalmente reclassifica o Event Store."""
    reclassified_count = 0

    if reclassify:
        jobs = repo.list_jobs()
        known_companies = sorted(
            {
                *(j.company for j in jobs if j.company.strip()),
                *(
                    str(ext.get("empresa") or ext.get("company") or "").strip()
                    for ext in external_jobs
                    if str(ext.get("empresa") or ext.get("company") or "").strip()
                ),
            }
        )
        all_messages = repo.list_email_messages()
        messages_by_thread: dict[str, list[EmailMessageRecord]] = {}
        for msg in all_messages:
            messages_by_thread.setdefault(msg.thread_root_id, []).append(msg)

        latest_map: dict[str, EmailClassificationRecord] = {}
        for msg in all_messages:
            envelope = msg.parse_envelope()
            thread_msgs = messages_by_thread.get(msg.thread_root_id, [])
            thread_ctx = _build_thread_context(
                thread_msgs,
                latest_map,
                exclude_message_id=msg.message_id,
            )
            classification = classify_envelope(
                envelope,
                config=config,
                llm_client=llm_client,
                thread_context=thread_ctx,
                known_companies=known_companies,
                version_suffix=version_suffix,
            )
            resolution = resolve_application(
                envelope,
                classification,
                jobs=jobs,
                config=config,
                repo=repo,
                external_jobs=external_jobs,
            )
            rec, inserted = repo.record_email_classification(
                msg.message_id,
                classification,
                application_key=resolution.application_key,
                job_slug=resolution.job_slug,
                needs_review=classification.needs_review,
            )
            latest_map[msg.message_id] = rec
            if inserted:
                reclassified_count += 1

    report = replay_projections(repo, config=config, external_jobs=external_jobs)
    return ReplayReport(
        messages_processed=report.messages_processed,
        reclassified_count=reclassified_count,
        reconciled_count=report.reconciled_count,
        jobs_projected=report.jobs_projected,
        state_sha256=report.state_sha256,
    )
