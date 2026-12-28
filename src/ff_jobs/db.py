"""Persistência SQLite e máquina de estados das vagas (`NEW` -> `READY_TO_APPLY` -> `APPLIED`)."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Any
from uuid import uuid4

from ff_jobs.salary import format_monthly_salary_values
from ff_jobs.schemas import (
    ApplicationStage,
    CollectionMethod,
    CutoffDetails,
    DismissReasonCode,
    DismissSource,
    EmailCategory,
    EmailClassification,
    ExternalJobRemote,
    JobSpec,
    RawEmailEnvelope,
    SalaryInfo,
    external_slug_from_id,
    strip_nul_bytes,
    validate_uuid4,
)


def _utc_now() -> datetime:
    return datetime.now(UTC)


class JobStatus(StrEnum):
    """Estados canônicos permitidos na coluna `jobs.status`."""

    NEW = "NEW"
    READY_TO_APPLY = "READY_TO_APPLY"
    APPLIED = "APPLIED"


class FFJobsDBError(Exception):
    """Erro base da camada de persistência SQLite."""


class JobNotFoundError(FFJobsDBError, LookupError):
    """Levantado quando um `slug` não existe na tabela `jobs`."""


class InvalidStateTransitionError(FFJobsDBError, ValueError):
    """Levantado em tentativas de transição inválida ou regressão de estado."""


class ClassificationNotFoundError(FFJobsDBError, LookupError):
    """Levantado quando uma classificação de e-mail não existe no banco."""


@dataclass(frozen=True, slots=True)
class JobRecord:
    """Representação imutável de uma linha da tabela `jobs`."""

    slug: str
    company: str
    title: str
    apply_url: str
    rebase_url: str
    salary: str | None
    hiring_models: tuple[str, ...]
    published_at: str | None
    raw_payload: dict[str, Any]
    status: JobStatus
    match_score: float | None
    cv_tex_path: str | None
    cv_pdf_path: str | None
    cv_sha256: str | None
    attempts: int
    last_error: str | None
    dismissed: bool
    created_at: str
    cv_generated_at: str | None
    applied_at: str | None
    updated_at: str
    stage: ApplicationStage | None = None
    stage_updated_at: str | None = None
    llm_provider: str | None = None
    extract_requested_model: str | None = None
    extract_actual_model: str | None = None
    synth_requested_model: str | None = None
    synth_actual_model: str | None = None
    salary_source: str | None = None
    salary_country: str | None = None
    salary_currency: str | None = None
    salary_monthly_min: float | None = None
    salary_monthly_max: float | None = None
    salary_confidence: float | None = None
    salary_rationale: str | None = None
    dismiss_source: str | None = None
    dismiss_reason_code: str | None = None
    cutoff_details_json: str | None = None
    job_spec_json: str | None = None
    source: str = "catalog"
    external_id: str | None = None
    enriched_at: str | None = None

    def format_monthly_salary(self) -> str:
        """Formata a faixa salarial mensal persistida nas colunas ortogonais do SQLite."""
        return format_monthly_salary_values(
            currency=self.salary_currency,
            monthly_min=self.salary_monthly_min,
            monthly_max=self.salary_monthly_max,
            source=self.salary_source,
            country=self.salary_country,
        )

    def parse_cutoff_details(self) -> CutoffDetails | None:
        """Desserializa e valida `cutoff_details_json`, ou retorna `None` se ausente."""
        if not self.cutoff_details_json:
            return None
        return CutoffDetails.model_validate_json(self.cutoff_details_json)

    def parse_job_spec(self) -> JobSpec | None:
        """Desserializa e valida `job_spec_json`, ou retorna `None` se ausente."""
        if not self.job_spec_json:
            return None
        return JobSpec.model_validate_json(self.job_spec_json)


@dataclass(frozen=True, slots=True)
class ReadyQueueItem(JobRecord):
    """Item da fila `READY_TO_APPLY` enriquecido com sinalização de duplicidade de `apply_url`."""

    duplicate_apply_url: bool = False
    duplicate_slugs: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class RefreshJobResult:
    """Resultado da re-sincronização seletiva de campos mutáveis de uma vaga existente."""

    slug: str
    updated: bool
    content_changed: bool
    ready_content_changed: bool


@dataclass(frozen=True, slots=True)
class ExternalSyncResult:
    """Resultado atômico do upsert de esqueleto externo e fila de enriquecimento."""

    slug: str
    external_id: str
    created: bool
    updated_remote: bool
    synced_applied: bool
    remote_closed: bool
    enqueued: bool
    requeued_link_changed: bool
    queue_state: str | None = None


@dataclass(frozen=True, slots=True)
class EmailSyncStateRecord:
    """Cursor incremental IMAP por pasta (`email_sync_state`)."""

    folder: str
    uidvalidity: int | None
    last_uid: int
    last_synced_at: str


@dataclass(frozen=True, slots=True)
class EmailMessageRecord:
    """Evento imutável de e-mail sanitizado (`email_messages`)."""

    message_id: str
    uid: int | None
    folder: str
    thread_root_id: str
    in_reply_to: str | None
    sender: str
    dkim_domain: str | None
    subject: str
    received_at: str
    raw_sha256: str
    envelope_json: str
    created_at: str

    def parse_envelope(self) -> RawEmailEnvelope:
        """Desserializa e valida `envelope_json` como `RawEmailEnvelope`."""
        return RawEmailEnvelope.model_validate_json(self.envelope_json)


@dataclass(frozen=True, slots=True)
class EmailClassificationRecord:
    """Classificação versionada de um e-mail (`email_classifications`)."""

    id: int
    message_id: str
    classifier_source: str
    classifier_version: str
    prompt_sha256: str | None
    category: EmailCategory
    confidence: float
    company: str | None
    role: str | None
    event_date: str | None
    next_step: str | None
    application_key: str | None
    job_slug: str | None
    evidence_quote: str
    needs_review: bool
    synced_remote: bool
    created_at: str


_APPLICATION_STAGES_SQL = ", ".join(f"'{stage.value}'" for stage in ApplicationStage)
_EMAIL_CATEGORIES_SQL = ", ".join(f"'{category.value}'" for category in EmailCategory)
_DISMISS_SOURCES_SQL = ", ".join(f"'{src.value}'" for src in DismissSource)
_DISMISS_REASON_CODES_SQL = ", ".join(f"'{code.value}'" for code in DismissReasonCode)
_COLLECTION_METHODS_SQL = (
    "'greenhouse_api', 'lever_api', 'ashby_api', 'jsonld', 'opengraph', 'manual'"
)
_EXTERNAL_STAGE_ORDER: dict[ApplicationStage, int] = {
    ApplicationStage.APPLIED_CONFIRMED: 1,
    ApplicationStage.ASSESSMENT: 2,
    ApplicationStage.INTERVIEW: 3,
    ApplicationStage.OFFER: 4,
    ApplicationStage.REJECTED: 5,
    ApplicationStage.WITHDRAWN: 6,
}

TABLES_SCHEMA_SQL = f"""
CREATE TABLE IF NOT EXISTS jobs (
    slug TEXT PRIMARY KEY CHECK (length(trim(slug)) > 0),
    company TEXT NOT NULL DEFAULT '',
    title TEXT NOT NULL DEFAULT '',
    apply_url TEXT NOT NULL DEFAULT '',
    rebase_url TEXT NOT NULL DEFAULT '',
    salary TEXT,
    hiring_models TEXT NOT NULL DEFAULT '[]',
    published_at TEXT,
    raw_payload TEXT NOT NULL DEFAULT '{{}}',
    status TEXT NOT NULL DEFAULT 'NEW'
        CHECK (status IN ('NEW', 'READY_TO_APPLY', 'APPLIED')),
    match_score REAL,
    cv_tex_path TEXT,
    cv_pdf_path TEXT,
    cv_sha256 TEXT,
    attempts INTEGER NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    last_error TEXT,
    dismissed INTEGER NOT NULL DEFAULT 0 CHECK (dismissed IN (0, 1)),
    created_at TEXT NOT NULL,
    cv_generated_at TEXT,
    applied_at TEXT,
    updated_at TEXT NOT NULL,
    stage TEXT
        CHECK (stage IS NULL OR stage IN ({_APPLICATION_STAGES_SQL})),
    stage_updated_at TEXT,
    llm_provider TEXT,
    extract_requested_model TEXT,
    extract_actual_model TEXT,
    synth_requested_model TEXT,
    synth_actual_model TEXT,
    salary_source TEXT
        CHECK (salary_source IS NULL OR salary_source IN ('announced', 'estimated')),
    salary_country TEXT,
    salary_currency TEXT,
    salary_monthly_min REAL,
    salary_monthly_max REAL,
    salary_confidence REAL,
    salary_rationale TEXT,
    dismiss_source TEXT
        CHECK (dismiss_source IS NULL OR dismiss_source IN ({_DISMISS_SOURCES_SQL})),
    dismiss_reason_code TEXT
        CHECK (dismiss_reason_code IS NULL OR dismiss_reason_code IN ({_DISMISS_REASON_CODES_SQL})),
    cutoff_details_json TEXT,
    job_spec_json TEXT,
    source TEXT NOT NULL DEFAULT 'catalog'
        CHECK (source IN ('catalog', 'rebase_external')),
    external_id TEXT,
    enriched_at TEXT
);

CREATE TABLE IF NOT EXISTS external_enrichment_queue (
    job_slug          TEXT PRIMARY KEY REFERENCES jobs(slug) ON DELETE CASCADE,
    url               TEXT CHECK (url IS NULL OR length(trim(url)) > 0),
    state             TEXT NOT NULL DEFAULT 'PENDING'
                      CHECK (state IN ('PENDING', 'DONE', 'NEEDS_MANUAL', 'FAILED')),
    attempts          INTEGER NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    next_retry_at     TEXT,
    collection_method TEXT
                      CHECK (
                          collection_method IS NULL
                          OR collection_method IN ({_COLLECTION_METHODS_SQL})
                      ),
    last_error        TEXT,
    updated_at        TEXT NOT NULL,
    completed_at      TEXT,
    lease_owner       TEXT,
    lease_expires_at  TEXT
);

CREATE TABLE IF NOT EXISTS email_sync_state (
    folder TEXT PRIMARY KEY CHECK (length(trim(folder)) > 0),
    uidvalidity INTEGER CHECK (uidvalidity IS NULL OR uidvalidity >= 0),
    last_uid INTEGER NOT NULL DEFAULT 0 CHECK (last_uid >= 0),
    last_synced_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS email_messages (
    message_id TEXT PRIMARY KEY CHECK (length(trim(message_id)) > 0),
    uid INTEGER CHECK (uid IS NULL OR uid >= 0),
    folder TEXT NOT NULL DEFAULT 'INBOX' CHECK (length(trim(folder)) > 0),
    thread_root_id TEXT NOT NULL CHECK (length(trim(thread_root_id)) > 0),
    in_reply_to TEXT,
    sender TEXT NOT NULL DEFAULT '',
    dkim_domain TEXT,
    subject TEXT NOT NULL DEFAULT '',
    received_at TEXT NOT NULL,
    raw_sha256 TEXT NOT NULL CHECK (length(raw_sha256) = 64),
    envelope_json TEXT NOT NULL DEFAULT '{{}}',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS email_classifications (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    message_id TEXT NOT NULL
        REFERENCES email_messages(message_id) ON DELETE CASCADE,
    classifier_source TEXT NOT NULL DEFAULT 'deterministic'
        CHECK (classifier_source IN ('deterministic', 'llm')),
    classifier_version TEXT NOT NULL CHECK (length(trim(classifier_version)) > 0),
    prompt_sha256 TEXT,
    category TEXT NOT NULL
        CHECK (category IN ({_EMAIL_CATEGORIES_SQL})),
    confidence REAL NOT NULL CHECK (confidence >= 0.0 AND confidence <= 1.0),
    company TEXT,
    role TEXT,
    event_date TEXT,
    next_step TEXT,
    application_key TEXT,
    job_slug TEXT
        REFERENCES jobs(slug) ON DELETE SET NULL,
    evidence_quote TEXT NOT NULL DEFAULT '',
    needs_review INTEGER NOT NULL DEFAULT 0 CHECK (needs_review IN (0, 1)),
    synced_remote INTEGER NOT NULL DEFAULT 0 CHECK (synced_remote IN (0, 1)),
    created_at TEXT NOT NULL,
    UNIQUE(message_id, classifier_version)
);
"""

INDEXES_SCHEMA_SQL = """
CREATE INDEX IF NOT EXISTS idx_jobs_status_dismissed
    ON jobs (status, dismissed);

CREATE INDEX IF NOT EXISTS idx_jobs_apply_url
    ON jobs (apply_url);

CREATE INDEX IF NOT EXISTS idx_jobs_stage
    ON jobs (stage);

CREATE INDEX IF NOT EXISTS idx_jobs_dismiss_source
    ON jobs (dismiss_source);

CREATE UNIQUE INDEX IF NOT EXISTS idx_jobs_external_id
    ON jobs (external_id)
    WHERE external_id IS NOT NULL;

CREATE INDEX IF NOT EXISTS idx_jobs_source_enriched
    ON jobs (source, enriched_at);

CREATE INDEX IF NOT EXISTS idx_enrich_queue_state_retry
    ON external_enrichment_queue (state, next_retry_at);

CREATE INDEX IF NOT EXISTS idx_email_messages_thread_root
    ON email_messages (thread_root_id);

CREATE INDEX IF NOT EXISTS idx_email_messages_received_at
    ON email_messages (received_at);

CREATE INDEX IF NOT EXISTS idx_email_messages_folder_uid
    ON email_messages (folder, uid);

CREATE INDEX IF NOT EXISTS idx_email_messages_dkim_domain
    ON email_messages (dkim_domain);

CREATE INDEX IF NOT EXISTS idx_email_classifications_message_id
    ON email_classifications (message_id);

CREATE INDEX IF NOT EXISTS idx_email_classifications_category
    ON email_classifications (category);

CREATE INDEX IF NOT EXISTS idx_email_classifications_application_key
    ON email_classifications (application_key);

CREATE INDEX IF NOT EXISTS idx_email_classifications_job_slug
    ON email_classifications (job_slug);

CREATE INDEX IF NOT EXISTS idx_email_classifications_needs_review
    ON email_classifications (needs_review);
"""

# Mantido por compatibilidade com referências externas ao DDL completo.
SCHEMA_SQL = f"{TABLES_SCHEMA_SQL}\n{INDEXES_SCHEMA_SQL}"

_BASE_JOB_COLUMNS: tuple[str, ...] = (
    "slug",
    "company",
    "title",
    "apply_url",
    "rebase_url",
    "salary",
    "hiring_models",
    "published_at",
    "raw_payload",
    "status",
    "match_score",
    "cv_tex_path",
    "cv_pdf_path",
    "cv_sha256",
    "attempts",
    "last_error",
    "dismissed",
    "created_at",
    "cv_generated_at",
    "applied_at",
    "updated_at",
)

_OPTIONAL_JOB_COLUMNS: tuple[str, ...] = (
    "stage",
    "stage_updated_at",
    "llm_provider",
    "extract_requested_model",
    "extract_actual_model",
    "synth_requested_model",
    "synth_actual_model",
    "salary_source",
    "salary_country",
    "salary_currency",
    "salary_monthly_min",
    "salary_monthly_max",
    "salary_confidence",
    "salary_rationale",
    "dismiss_source",
    "dismiss_reason_code",
    "cutoff_details_json",
    "job_spec_json",
    "source",
    "external_id",
    "enriched_at",
)


def _jobs_select_sql(conn: sqlite3.Connection) -> str:
    """Projeta colunas nomeadas de `jobs`, tolerando DBs legados sem migração e rollbacks."""
    existing = {
        str(row["name"]) for row in conn.execute("PRAGMA table_info('jobs');").fetchall()
    }
    projected: list[str] = list(_BASE_JOB_COLUMNS)
    for col in _OPTIONAL_JOB_COLUMNS:
        if col in existing:
            projected.append(col)
        elif col == "source":
            projected.append("'catalog' AS source")
        else:
            projected.append(f"NULL AS {col}")
    return ", ".join(projected)


def _opt_row_str(row: sqlite3.Row, row_keys: Sequence[str], col: str) -> str | None:
    if col not in row_keys:
        return None
    val = row[col]
    return str(val) if val is not None else None


def _opt_row_float(row: sqlite3.Row, row_keys: Sequence[str], col: str) -> float | None:
    if col not in row_keys:
        return None
    val = row[col]
    return float(val) if val is not None else None


def _normalize_dismiss_source(value: DismissSource | str | None) -> str | None:
    if value is None:
        return None
    return DismissSource(value).value


def _normalize_dismiss_reason_code(value: DismissReasonCode | str | None) -> str | None:
    if value is None:
        return None
    return DismissReasonCode(value).value


def _row_to_job_record(row: sqlite3.Row) -> JobRecord:
    raw_models = json.loads(row["hiring_models"]) if row["hiring_models"] else []
    raw_payload = json.loads(row["raw_payload"]) if row["raw_payload"] else {}
    row_keys = row.keys()
    raw_stage = _opt_row_str(row, row_keys, "stage")
    return JobRecord(
        slug=str(row["slug"]),
        company=str(row["company"]),
        title=str(row["title"]),
        apply_url=str(row["apply_url"]),
        rebase_url=str(row["rebase_url"]),
        salary=str(row["salary"]) if row["salary"] is not None else None,
        hiring_models=tuple(str(item) for item in raw_models),
        published_at=str(row["published_at"]) if row["published_at"] is not None else None,
        raw_payload=dict(raw_payload) if isinstance(raw_payload, dict) else {},
        status=JobStatus(str(row["status"])),
        match_score=float(row["match_score"]) if row["match_score"] is not None else None,
        cv_tex_path=str(row["cv_tex_path"]) if row["cv_tex_path"] is not None else None,
        cv_pdf_path=str(row["cv_pdf_path"]) if row["cv_pdf_path"] is not None else None,
        cv_sha256=str(row["cv_sha256"]) if row["cv_sha256"] is not None else None,
        attempts=int(row["attempts"]),
        last_error=str(row["last_error"]) if row["last_error"] is not None else None,
        dismissed=bool(row["dismissed"]),
        created_at=str(row["created_at"]),
        cv_generated_at=(
            str(row["cv_generated_at"]) if row["cv_generated_at"] is not None else None
        ),
        applied_at=str(row["applied_at"]) if row["applied_at"] is not None else None,
        updated_at=str(row["updated_at"]),
        stage=ApplicationStage(raw_stage) if raw_stage is not None else None,
        stage_updated_at=_opt_row_str(row, row_keys, "stage_updated_at"),
        llm_provider=_opt_row_str(row, row_keys, "llm_provider"),
        extract_requested_model=_opt_row_str(row, row_keys, "extract_requested_model"),
        extract_actual_model=_opt_row_str(row, row_keys, "extract_actual_model"),
        synth_requested_model=_opt_row_str(row, row_keys, "synth_requested_model"),
        synth_actual_model=_opt_row_str(row, row_keys, "synth_actual_model"),
        salary_source=_opt_row_str(row, row_keys, "salary_source"),
        salary_country=_opt_row_str(row, row_keys, "salary_country"),
        salary_currency=_opt_row_str(row, row_keys, "salary_currency"),
        salary_monthly_min=_opt_row_float(row, row_keys, "salary_monthly_min"),
        salary_monthly_max=_opt_row_float(row, row_keys, "salary_monthly_max"),
        salary_confidence=_opt_row_float(row, row_keys, "salary_confidence"),
        salary_rationale=_opt_row_str(row, row_keys, "salary_rationale"),
        dismiss_source=_opt_row_str(row, row_keys, "dismiss_source"),
        dismiss_reason_code=_opt_row_str(row, row_keys, "dismiss_reason_code"),
        cutoff_details_json=_opt_row_str(row, row_keys, "cutoff_details_json"),
        job_spec_json=_opt_row_str(row, row_keys, "job_spec_json"),
        source=_opt_row_str(row, row_keys, "source") or "catalog",
        external_id=_opt_row_str(row, row_keys, "external_id"),
        enriched_at=_opt_row_str(row, row_keys, "enriched_at"),
    )


def _row_to_sync_state(row: sqlite3.Row) -> EmailSyncStateRecord:
    return EmailSyncStateRecord(
        folder=str(row["folder"]),
        uidvalidity=int(row["uidvalidity"]) if row["uidvalidity"] is not None else None,
        last_uid=int(row["last_uid"]),
        last_synced_at=str(row["last_synced_at"]),
    )


def _row_to_email_message(row: sqlite3.Row) -> EmailMessageRecord:
    return EmailMessageRecord(
        message_id=str(row["message_id"]),
        uid=int(row["uid"]) if row["uid"] is not None else None,
        folder=str(row["folder"]),
        thread_root_id=str(row["thread_root_id"]),
        in_reply_to=str(row["in_reply_to"]) if row["in_reply_to"] is not None else None,
        sender=str(row["sender"]),
        dkim_domain=str(row["dkim_domain"]) if row["dkim_domain"] is not None else None,
        subject=str(row["subject"]),
        received_at=str(row["received_at"]),
        raw_sha256=str(row["raw_sha256"]),
        envelope_json=str(row["envelope_json"]),
        created_at=str(row["created_at"]),
    )


def _row_to_email_classification(row: sqlite3.Row) -> EmailClassificationRecord:
    return EmailClassificationRecord(
        id=int(row["id"]),
        message_id=str(row["message_id"]),
        classifier_source=str(row["classifier_source"]),
        classifier_version=str(row["classifier_version"]),
        prompt_sha256=str(row["prompt_sha256"]) if row["prompt_sha256"] is not None else None,
        category=EmailCategory(str(row["category"])),
        confidence=float(row["confidence"]),
        company=str(row["company"]) if row["company"] is not None else None,
        role=str(row["role"]) if row["role"] is not None else None,
        event_date=str(row["event_date"]) if row["event_date"] is not None else None,
        next_step=str(row["next_step"]) if row["next_step"] is not None else None,
        application_key=(
            str(row["application_key"]) if row["application_key"] is not None else None
        ),
        job_slug=str(row["job_slug"]) if row["job_slug"] is not None else None,
        evidence_quote=str(row["evidence_quote"]),
        needs_review=bool(row["needs_review"]),
        synced_remote=bool(row["synced_remote"]),
        created_at=str(row["created_at"]),
    )


class JobRepository:
    """Repositório SQLite com contexto transacional explícito e máquina de estados estrita."""

    def __init__(
        self,
        db_path: Path | str,
        *,
        clock: Callable[[], datetime] = _utc_now,
        auto_migrate: bool = True,
    ) -> None:
        self._clock = clock
        self._keepalive_conn: sqlite3.Connection | None = None
        self._use_uri = False

        if str(db_path) == ":memory:":
            self._db_target = f"file:ff_jobs_{uuid4().hex}?mode=memory&cache=shared"
            self._use_uri = True
            self._keepalive_conn = self._open_connection()
            self.db_path: Path | None = None
        else:
            resolved = Path(db_path).expanduser()
            resolved.parent.mkdir(parents=True, exist_ok=True)
            self._db_target = str(resolved)
            self.db_path = resolved

        if auto_migrate:
            self.migrate()

    def close(self) -> None:
        """Libera conexão keepalive caso o banco tenha sido aberto em `:memory:`."""
        if self._keepalive_conn is not None:
            self._keepalive_conn.close()
            self._keepalive_conn = None

    def _now_iso(self) -> str:
        return self._clock().isoformat()

    def _open_connection(self, *, isolation_level: str | None = "") -> sqlite3.Connection:
        conn = sqlite3.connect(
            self._db_target,
            uri=self._use_uri,
            timeout=10.0,
            isolation_level=isolation_level,
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode = WAL;")
        conn.execute("PRAGMA foreign_keys = ON;")
        conn.execute("PRAGMA busy_timeout = 5000;")
        return conn

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        """Abre contexto transacional com `COMMIT` automático ou `ROLLBACK` em caso de exceção."""
        conn = self._open_connection()
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    @contextmanager
    def immediate_transaction(self) -> Iterator[sqlite3.Connection]:
        """Abre transação `BEGIN IMMEDIATE` serializando escritas concorrentes no SQLite WAL."""
        conn = self._open_connection(isolation_level=None)
        try:
            conn.execute("BEGIN IMMEDIATE")
            try:
                yield conn
            except BaseException:
                conn.execute("ROLLBACK")
                raise
            else:
                conn.execute("COMMIT")
        finally:
            conn.close()

    def migrate(self) -> None:
        """Executa migração idempotente das tabelas `jobs` e do Event Store de e-mails."""
        with self.transaction() as conn:
            conn.executescript(TABLES_SCHEMA_SQL)

            job_columns = {
                str(row["name"])
                for row in conn.execute("PRAGMA table_info('jobs');").fetchall()
            }
            if "stage" not in job_columns:
                conn.execute(
                    f"""
                    ALTER TABLE jobs
                    ADD COLUMN stage TEXT
                        CHECK (stage IS NULL OR stage IN ({_APPLICATION_STAGES_SQL}))
                    """
                )
            if "stage_updated_at" not in job_columns:
                conn.execute("ALTER TABLE jobs ADD COLUMN stage_updated_at TEXT")
            for llm_col in (
                "llm_provider",
                "extract_requested_model",
                "extract_actual_model",
                "synth_requested_model",
                "synth_actual_model",
            ):
                if llm_col not in job_columns:
                    conn.execute(f"ALTER TABLE jobs ADD COLUMN {llm_col} TEXT")

            if "salary_source" not in job_columns:
                conn.execute(
                    """
                    ALTER TABLE jobs
                    ADD COLUMN salary_source TEXT
                        CHECK (salary_source IS NULL OR salary_source IN ('announced', 'estimated'))
                    """
                )
            for sal_text_col in ("salary_country", "salary_currency", "salary_rationale"):
                if sal_text_col not in job_columns:
                    conn.execute(f"ALTER TABLE jobs ADD COLUMN {sal_text_col} TEXT")
            for sal_real_col in ("salary_monthly_min", "salary_monthly_max", "salary_confidence"):
                if sal_real_col not in job_columns:
                    conn.execute(f"ALTER TABLE jobs ADD COLUMN {sal_real_col} REAL")

            if "dismiss_source" not in job_columns:
                conn.execute(
                    f"""
                    ALTER TABLE jobs
                    ADD COLUMN dismiss_source TEXT
                        CHECK (dismiss_source IS NULL OR dismiss_source IN ({_DISMISS_SOURCES_SQL}))
                    """
                )
            if "dismiss_reason_code" not in job_columns:
                conn.execute(
                    f"""
                    ALTER TABLE jobs
                    ADD COLUMN dismiss_reason_code TEXT
                        CHECK (
                            dismiss_reason_code IS NULL
                            OR dismiss_reason_code IN ({_DISMISS_REASON_CODES_SQL})
                        )
                    """
                )
            for audit_text_col in ("cutoff_details_json", "job_spec_json"):
                if audit_text_col not in job_columns:
                    conn.execute(f"ALTER TABLE jobs ADD COLUMN {audit_text_col} TEXT")

            if "source" not in job_columns:
                conn.execute(
                    """
                    ALTER TABLE jobs
                    ADD COLUMN source TEXT NOT NULL DEFAULT 'catalog'
                        CHECK (source IN ('catalog', 'rebase_external'))
                    """
                )
            if "external_id" not in job_columns:
                conn.execute("ALTER TABLE jobs ADD COLUMN external_id TEXT")
            if "enriched_at" not in job_columns:
                conn.execute("ALTER TABLE jobs ADD COLUMN enriched_at TEXT")

            queue_columns = {
                str(row["name"])
                for row in conn.execute(
                    "PRAGMA table_info('external_enrichment_queue');"
                ).fetchall()
            }
            if "lease_owner" not in queue_columns:
                conn.execute(
                    "ALTER TABLE external_enrichment_queue ADD COLUMN lease_owner TEXT"
                )
            if "lease_expires_at" not in queue_columns:
                conn.execute(
                    "ALTER TABLE external_enrichment_queue ADD COLUMN lease_expires_at TEXT"
                )

            conn.executescript(INDEXES_SCHEMA_SQL)

    def get_job(self, slug: str) -> JobRecord | None:
        """Busca uma vaga pelo `slug`, ou retorna `None` se inexistente."""
        with self.transaction() as conn:
            cols_sql = _jobs_select_sql(conn)
            row = conn.execute(
                f"SELECT {cols_sql} FROM jobs WHERE slug = ?",
                (slug,),
            ).fetchone()
        return _row_to_job_record(row) if row is not None else None

    def get_job_by_external_id(self, external_id: str) -> JobRecord | None:
        """Busca uma vaga externa pelo UUID v4 `external_id`, ou retorna `None`."""
        clean_id = validate_uuid4(external_id)
        with self.transaction() as conn:
            cols_sql = _jobs_select_sql(conn)
            row = conn.execute(
                f"SELECT {cols_sql} FROM jobs WHERE external_id = ?",
                (clean_id,),
            ).fetchone()
        return _row_to_job_record(row) if row is not None else None

    def _require_job_in_tx(self, conn: sqlite3.Connection, slug: str) -> JobRecord:
        cols_sql = _jobs_select_sql(conn)
        row = conn.execute(
            f"SELECT {cols_sql} FROM jobs WHERE slug = ?",
            (slug,),
        ).fetchone()
        if row is None:
            raise JobNotFoundError(f"Vaga não encontrada no SQLite: {slug!r}")
        return _row_to_job_record(row)

    def upsert_new_job(
        self,
        slug: str,
        company: str,
        title: str,
        apply_url: str,
        rebase_url: str = "",
        salary: str | None = None,
        hiring_models: Sequence[str] | None = None,
        published_at: str | None = None,
        raw_payload: Mapping[str, Any] | None = None,
    ) -> bool:
        """Insere nova vaga como `NEW` via `INSERT OR IGNORE`, sem regredir vagas existentes.

        Retorna `True` se a vaga foi inserida agora, ou `False` se o `slug` já existia.
        """
        clean_slug = slug.strip()
        if not clean_slug:
            raise ValueError("O campo 'slug' não pode ser vazio.")

        now = self._now_iso()
        models_json = json.dumps(list(hiring_models or []), ensure_ascii=False)
        payload_json = json.dumps(dict(raw_payload or {}), ensure_ascii=False)

        with self.transaction() as conn:
            cursor = conn.execute(
                """
                INSERT OR IGNORE INTO jobs (
                    slug, company, title, apply_url, rebase_url, salary,
                    hiring_models, published_at, raw_payload, status,
                    attempts, dismissed, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'NEW', 0, 0, ?, ?)
                """,
                (
                    clean_slug,
                    company,
                    title,
                    apply_url,
                    rebase_url,
                    salary,
                    models_json,
                    published_at,
                    payload_json,
                    now,
                    now,
                ),
            )
            return cursor.rowcount == 1

    def refresh_existing_job(
        self,
        slug: str,
        *,
        company: str = "",
        title: str = "",
        apply_url: str = "",
        rebase_url: str = "",
        salary: str | None = None,
        hiring_models: Sequence[str] | None = None,
        published_at: str | None = None,
        raw_payload: Mapping[str, Any] | None = None,
    ) -> RefreshJobResult:
        """Atualiza campos mutáveis de vaga existente sem regredir `APPLIED` ou `READY_TO_APPLY`.

        Trava rigorosa de não-regressão (ADR-0002):
        - Jamais rebaixa ou altera `APPLIED`.
        - Jamais apaga `cv_tex_path`, `cv_pdf_path`, `cv_sha256` ou `dismiss_source='manual'`.
        - Sinaliza `ready_content_changed=True` quando conteúdo mutável de `READY_TO_APPLY` muda.
        """
        clean_slug = slug.strip()
        if not clean_slug:
            raise ValueError("O campo 'slug' não pode ser vazio.")

        now = self._now_iso()
        with self.transaction() as conn:
            current = self._require_job_in_tx(conn, clean_slug)
            if current.status == JobStatus.APPLIED:
                return RefreshJobResult(
                    slug=clean_slug,
                    updated=False,
                    content_changed=False,
                    ready_content_changed=False,
                )

            new_company = company if company else current.company
            new_title = title if title else current.title
            new_apply_url = apply_url if apply_url else current.apply_url
            new_rebase_url = rebase_url if rebase_url else current.rebase_url
            new_salary = salary if salary is not None else current.salary
            new_models = (
                tuple(str(m) for m in hiring_models)
                if hiring_models is not None
                else current.hiring_models
            )
            new_published_at = published_at if published_at is not None else current.published_at
            new_payload = dict(raw_payload) if raw_payload is not None else current.raw_payload

            changed = (
                new_company != current.company
                or new_title != current.title
                or new_apply_url != current.apply_url
                or new_rebase_url != current.rebase_url
                or new_salary != current.salary
                or new_models != current.hiring_models
                or new_published_at != current.published_at
                or new_payload != current.raw_payload
            )
            if not changed:
                return RefreshJobResult(
                    slug=clean_slug,
                    updated=False,
                    content_changed=False,
                    ready_content_changed=False,
                )

            models_json = json.dumps(list(new_models), ensure_ascii=False)
            payload_json = json.dumps(new_payload, ensure_ascii=False)
            conn.execute(
                """
                UPDATE jobs
                SET company = ?,
                    title = ?,
                    apply_url = ?,
                    rebase_url = ?,
                    salary = ?,
                    hiring_models = ?,
                    published_at = ?,
                    raw_payload = ?,
                    updated_at = ?
                WHERE slug = ? AND status != 'APPLIED'
                """,
                (
                    new_company,
                    new_title,
                    new_apply_url,
                    new_rebase_url,
                    new_salary,
                    models_json,
                    new_published_at,
                    payload_json,
                    now,
                    clean_slug,
                ),
            )
            return RefreshJobResult(
                slug=clean_slug,
                updated=True,
                content_changed=True,
                ready_content_changed=(current.status == JobStatus.READY_TO_APPLY),
            )

    def sync_already_applied(
        self,
        slug: str,
        *,
        company: str = "",
        title: str = "",
        apply_url: str = "",
        rebase_url: str = "",
        salary: str | None = None,
        hiring_models: Sequence[str] | None = None,
        published_at: str | None = None,
        raw_payload: Mapping[str, Any] | None = None,
    ) -> JobRecord:
        """Insere ou avança vaga já em `aplicada`/`processo`/`oferta` no Rebase para `APPLIED`."""
        clean_slug = slug.strip()
        if not clean_slug:
            raise ValueError("O campo 'slug' não pode ser vazio.")

        now = self._now_iso()
        models_json = json.dumps(list(hiring_models or []), ensure_ascii=False)
        payload_json = json.dumps(dict(raw_payload or {}), ensure_ascii=False)

        with self.transaction() as conn:
            conn.execute(
                """
                INSERT INTO jobs (
                    slug, company, title, apply_url, rebase_url, salary,
                    hiring_models, published_at, raw_payload, status,
                    attempts, dismissed, created_at, applied_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'APPLIED', 0, 0, ?, ?, ?)
                ON CONFLICT(slug) DO UPDATE SET
                    status = 'APPLIED',
                    applied_at = COALESCE(jobs.applied_at, excluded.applied_at),
                    updated_at = excluded.updated_at,
                    company = CASE
                        WHEN jobs.company = '' THEN excluded.company
                        ELSE jobs.company
                    END,
                    title = CASE
                        WHEN jobs.title = '' THEN excluded.title
                        ELSE jobs.title
                    END,
                    apply_url = CASE
                        WHEN jobs.apply_url = '' THEN excluded.apply_url
                        ELSE jobs.apply_url
                    END,
                    rebase_url = CASE
                        WHEN jobs.rebase_url = '' THEN excluded.rebase_url
                        ELSE jobs.rebase_url
                    END,
                    salary = COALESCE(jobs.salary, excluded.salary),
                    published_at = COALESCE(jobs.published_at, excluded.published_at)
                """,
                (
                    clean_slug,
                    company,
                    title,
                    apply_url,
                    rebase_url,
                    salary,
                    models_json,
                    published_at,
                    payload_json,
                    now,
                    now,
                    now,
                ),
            )
            return self._require_job_in_tx(conn, clean_slug)

    def list_pending_for_build(self, limit: int, max_attempts: int = 3) -> list[JobRecord]:
        """Lista vagas elegíveis para build (`NEW`, `dismissed = 0`, `attempts < max_attempts`).

        Exclui vagas externas não enriquecidas (`source = 'rebase_external'` com
        `enriched_at IS NULL`) ou sem `description_md`/`description` útil (`RF-INT-001`).
        """
        if limit < 0:
            raise ValueError("O parâmetro 'limit' deve ser >= 0.")
        if max_attempts < 1:
            raise ValueError("O parâmetro 'max_attempts' deve ser >= 1.")
        if limit == 0:
            return []

        with self.transaction() as conn:
            existing_cols = {
                str(row["name"])
                for row in conn.execute("PRAGMA table_info('jobs');").fetchall()
            }
            cols_sql = _jobs_select_sql(conn)
            extra_filter = (
                "AND NOT (source = 'rebase_external' AND enriched_at IS NULL)"
                if ("source" in existing_cols and "enriched_at" in existing_cols)
                else ""
            )
            rows = conn.execute(
                f"""
                SELECT {cols_sql}
                FROM jobs
                WHERE status = 'NEW'
                  AND dismissed = 0
                  AND attempts < ?
                  {extra_filter}
                ORDER BY COALESCE(published_at, '') DESC, created_at ASC, slug ASC
                """,
                (max_attempts,),
            ).fetchall()

        eligible: list[JobRecord] = []
        for row in rows:
            rec = _row_to_job_record(row)
            if rec.source == "rebase_external":
                if not rec.enriched_at:
                    continue
                desc_text = str(
                    rec.raw_payload.get("description_md")
                    or rec.raw_payload.get("description")
                    or ""
                ).strip()
                if not desc_text:
                    continue
            eligible.append(rec)
            if len(eligible) >= limit:
                break
        return eligible

    def mark_ready_to_apply(
        self,
        slug: str,
        match_score: float,
        tex_path: str | Path,
        pdf_path: str | Path,
        sha256: str,
        *,
        llm_provider: str | None = None,
        extract_requested_model: str | None = None,
        extract_actual_model: str | None = None,
        synth_requested_model: str | None = None,
        synth_actual_model: str | None = None,
        salary_info: SalaryInfo | None = None,
        cutoff_details: CutoffDetails | None = None,
        job_spec: JobSpec | None = None,
    ) -> JobRecord:
        """Transiciona `NEW` -> `READY_TO_APPLY`, grava artefatos e limpa `last_error`."""
        now = self._now_iso()
        with self.transaction() as conn:
            current = self._require_job_in_tx(conn, slug)
            if current.status != JobStatus.NEW:
                raise InvalidStateTransitionError(
                    f"Transição inválida para READY_TO_APPLY em {slug!r}: "
                    f"estado atual é {current.status.value} (esperado NEW)."
                )
            conn.execute(
                """
                UPDATE jobs
                SET status = 'READY_TO_APPLY',
                    match_score = ?,
                    cv_tex_path = ?,
                    cv_pdf_path = ?,
                    cv_sha256 = ?,
                    last_error = NULL,
                    dismiss_source = NULL,
                    dismiss_reason_code = NULL,
                    cv_generated_at = ?,
                    llm_provider = COALESCE(?, llm_provider),
                    extract_requested_model = COALESCE(?, extract_requested_model),
                    extract_actual_model = COALESCE(?, extract_actual_model),
                    synth_requested_model = COALESCE(?, synth_requested_model),
                    synth_actual_model = COALESCE(?, synth_actual_model),
                    salary_source = COALESCE(?, salary_source),
                    salary_country = COALESCE(?, salary_country),
                    salary_currency = COALESCE(?, salary_currency),
                    salary_monthly_min = COALESCE(?, salary_monthly_min),
                    salary_monthly_max = COALESCE(?, salary_monthly_max),
                    salary_confidence = COALESCE(?, salary_confidence),
                    salary_rationale = COALESCE(?, salary_rationale),
                    cutoff_details_json = COALESCE(?, cutoff_details_json),
                    job_spec_json = COALESCE(?, job_spec_json),
                    updated_at = ?
                WHERE slug = ? AND status = 'NEW'
                """,
                (
                    float(match_score),
                    str(tex_path),
                    str(pdf_path),
                    sha256,
                    now,
                    llm_provider,
                    extract_requested_model,
                    extract_actual_model,
                    synth_requested_model,
                    synth_actual_model,
                    salary_info.source if salary_info else None,
                    salary_info.country if salary_info else None,
                    salary_info.currency if salary_info else None,
                    salary_info.monthly_min if salary_info else None,
                    salary_info.monthly_max if salary_info else None,
                    salary_info.confidence if salary_info else None,
                    salary_info.rationale if salary_info else None,
                    cutoff_details.model_dump_json() if cutoff_details else None,
                    job_spec.model_dump_json() if job_spec else None,
                    now,
                    slug,
                ),
            )
            return self._require_job_in_tx(conn, slug)

    def record_build_failure(
        self,
        slug: str,
        error_msg: str,
        *,
        llm_provider: str | None = None,
        extract_requested_model: str | None = None,
        extract_actual_model: str | None = None,
        synth_requested_model: str | None = None,
        synth_actual_model: str | None = None,
        salary_info: SalaryInfo | None = None,
        cutoff_details: CutoffDetails | None = None,
        job_spec: JobSpec | None = None,
        max_attempts: int = 3,
    ) -> JobRecord:
        """Incrementa `attempts`, registra `last_error` e marca `build_exhausted` no limite."""
        if max_attempts < 1:
            raise ValueError("O parâmetro 'max_attempts' deve ser >= 1.")
        now = self._now_iso()
        with self.transaction() as conn:
            current = self._require_job_in_tx(conn, slug)
            if current.status != JobStatus.NEW:
                raise InvalidStateTransitionError(
                    f"Não é permitido registrar falha de build para {slug!r} em estado "
                    f"{current.status.value} (apenas vagas NEW podem registrar falha)."
                )
            exhausted = current.attempts + 1 >= max_attempts
            new_source = DismissSource.BUILD_EXHAUSTED.value if exhausted else None
            new_reason_code = DismissReasonCode.BUILD_FAILED.value if exhausted else None
            conn.execute(
                """
                UPDATE jobs
                SET attempts = attempts + 1,
                    last_error = ?,
                    status = 'NEW',
                    dismiss_source = COALESCE(?, dismiss_source),
                    dismiss_reason_code = COALESCE(?, dismiss_reason_code),
                    llm_provider = COALESCE(?, llm_provider),
                    extract_requested_model = COALESCE(?, extract_requested_model),
                    extract_actual_model = COALESCE(?, extract_actual_model),
                    synth_requested_model = COALESCE(?, synth_requested_model),
                    synth_actual_model = COALESCE(?, synth_actual_model),
                    salary_source = COALESCE(?, salary_source),
                    salary_country = COALESCE(?, salary_country),
                    salary_currency = COALESCE(?, salary_currency),
                    salary_monthly_min = COALESCE(?, salary_monthly_min),
                    salary_monthly_max = COALESCE(?, salary_monthly_max),
                    salary_confidence = COALESCE(?, salary_confidence),
                    salary_rationale = COALESCE(?, salary_rationale),
                    cutoff_details_json = COALESCE(?, cutoff_details_json),
                    job_spec_json = COALESCE(?, job_spec_json),
                    updated_at = ?
                WHERE slug = ? AND status = 'NEW'
                """,
                (
                    error_msg,
                    new_source,
                    new_reason_code,
                    llm_provider,
                    extract_requested_model,
                    extract_actual_model,
                    synth_requested_model,
                    synth_actual_model,
                    salary_info.source if salary_info else None,
                    salary_info.country if salary_info else None,
                    salary_info.currency if salary_info else None,
                    salary_info.monthly_min if salary_info else None,
                    salary_info.monthly_max if salary_info else None,
                    salary_info.confidence if salary_info else None,
                    salary_info.rationale if salary_info else None,
                    cutoff_details.model_dump_json() if cutoff_details else None,
                    job_spec.model_dump_json() if job_spec else None,
                    now,
                    slug,
                ),
            )
            return self._require_job_in_tx(conn, slug)

    def mark_dismissed(
        self,
        slug: str,
        reason: str | None = None,
        *,
        match_score: float | None = None,
        llm_provider: str | None = None,
        extract_requested_model: str | None = None,
        extract_actual_model: str | None = None,
        salary_info: SalaryInfo | None = None,
        dismiss_source: DismissSource | str | None = None,
        dismiss_reason_code: DismissReasonCode | str | None = None,
        cutoff_details: CutoffDetails | None = None,
        job_spec: JobSpec | None = None,
    ) -> JobRecord:
        """Marca `dismissed = 1` preservando o `status` atual e gravando auditoria estruturada."""
        norm_source = _normalize_dismiss_source(dismiss_source)
        norm_reason_code = _normalize_dismiss_reason_code(dismiss_reason_code)
        now = self._now_iso()
        with self.transaction() as conn:
            self._require_job_in_tx(conn, slug)
            conn.execute(
                """
                UPDATE jobs
                SET dismissed = 1,
                    match_score = COALESCE(?, match_score),
                    last_error = COALESCE(?, last_error),
                    dismiss_source = COALESCE(?, dismiss_source),
                    dismiss_reason_code = COALESCE(?, dismiss_reason_code),
                    cutoff_details_json = COALESCE(?, cutoff_details_json),
                    job_spec_json = COALESCE(?, job_spec_json),
                    llm_provider = COALESCE(?, llm_provider),
                    extract_requested_model = COALESCE(?, extract_requested_model),
                    extract_actual_model = COALESCE(?, extract_actual_model),
                    salary_source = COALESCE(?, salary_source),
                    salary_country = COALESCE(?, salary_country),
                    salary_currency = COALESCE(?, salary_currency),
                    salary_monthly_min = COALESCE(?, salary_monthly_min),
                    salary_monthly_max = COALESCE(?, salary_monthly_max),
                    salary_confidence = COALESCE(?, salary_confidence),
                    salary_rationale = COALESCE(?, salary_rationale),
                    updated_at = ?
                WHERE slug = ?
                """,
                (
                    match_score,
                    reason,
                    norm_source,
                    norm_reason_code,
                    cutoff_details.model_dump_json() if cutoff_details else None,
                    job_spec.model_dump_json() if job_spec else None,
                    llm_provider,
                    extract_requested_model,
                    extract_actual_model,
                    salary_info.source if salary_info else None,
                    salary_info.country if salary_info else None,
                    salary_info.currency if salary_info else None,
                    salary_info.monthly_min if salary_info else None,
                    salary_info.monthly_max if salary_info else None,
                    salary_info.confidence if salary_info else None,
                    salary_info.rationale if salary_info else None,
                    now,
                    slug,
                ),
            )
            return self._require_job_in_tx(conn, slug)

    def reopen_dismissed(self, slug: str) -> JobRecord:
        """Reabre uma vaga descartada (`dismissed = 0`), limpando `last_error` e auditoria."""
        now = self._now_iso()
        with self.transaction() as conn:
            self._require_job_in_tx(conn, slug)
            conn.execute(
                """
                UPDATE jobs
                SET dismissed = 0,
                    last_error = NULL,
                    dismiss_source = NULL,
                    dismiss_reason_code = NULL,
                    updated_at = ?
                WHERE slug = ?
                """,
                (now, slug),
            )
            return self._require_job_in_tx(conn, slug)

    def reactivate_cutoff_job(
        self,
        slug: str,
        *,
        cutoff_details: CutoffDetails,
        match_score: float,
    ) -> JobRecord:
        """Reativa exclusivamente vaga `NEW` com `dismiss_source='cutoff'`.

        Defesa em profundidade: jamais reativa vagas `manual`, `remote`, `READY_TO_APPLY`
        ou `APPLIED`.
        """
        now = self._now_iso()
        with self.transaction() as conn:
            current = self._require_job_in_tx(conn, slug)
            if current.status != JobStatus.NEW:
                raise InvalidStateTransitionError(
                    f"Não é permitido reativar {slug!r} em estado {current.status.value} "
                    "(esperado NEW)."
                )
            if not current.dismissed:
                raise InvalidStateTransitionError(
                    f"A vaga {slug!r} não está descartada (dismissed=0)."
                )
            if current.dismiss_source != DismissSource.CUTOFF.value:
                raise InvalidStateTransitionError(
                    f"Proteção de decisão: {slug!r} possui "
                    f"dismiss_source={current.dismiss_source!r} (permitido apenas 'cutoff')."
                )
            cursor = conn.execute(
                """
                UPDATE jobs
                SET dismissed = 0,
                    last_error = NULL,
                    dismiss_source = NULL,
                    dismiss_reason_code = NULL,
                    match_score = ?,
                    cutoff_details_json = ?,
                    updated_at = ?
                WHERE slug = ?
                  AND status = 'NEW'
                  AND dismissed = 1
                  AND dismiss_source = 'cutoff'
                """,
                (
                    float(match_score),
                    cutoff_details.model_dump_json(),
                    now,
                    slug,
                ),
            )
            if cursor.rowcount != 1:
                raise InvalidStateTransitionError(
                    f"Falha ao reativar vaga de cutoff {slug!r}: condição de guarda não satisfeita."
                )
            return self._require_job_in_tx(conn, slug)

    def reset_exhausted_build_job(
        self,
        slug: str,
        *,
        max_attempts: int = 3,
    ) -> JobRecord:
        """Zera `attempts` exclusivamente para vaga `NEW` não descartada e `build_exhausted`."""
        if max_attempts < 1:
            raise ValueError("O parâmetro 'max_attempts' deve ser >= 1.")
        now = self._now_iso()
        with self.transaction() as conn:
            current = self._require_job_in_tx(conn, slug)
            if current.status != JobStatus.NEW:
                raise InvalidStateTransitionError(
                    f"Não é permitido zerar tentativas de {slug!r} em estado "
                    f"{current.status.value} (esperado NEW)."
                )
            if current.dismissed:
                raise InvalidStateTransitionError(
                    f"Não é permitido zerar tentativas de vaga descartada {slug!r} "
                    f"(dismiss_source={current.dismiss_source!r})."
                )
            is_exhausted = (
                current.attempts >= max_attempts
                or current.dismiss_source == DismissSource.BUILD_EXHAUSTED.value
            )
            if not is_exhausted:
                raise InvalidStateTransitionError(
                    f"A vaga {slug!r} não atingiu exaustão de build "
                    f"(attempts={current.attempts} < {max_attempts})."
                )
            conn.execute(
                """
                UPDATE jobs
                SET attempts = 0,
                    last_error = NULL,
                    dismiss_source = NULL,
                    dismiss_reason_code = NULL,
                    updated_at = ?
                WHERE slug = ?
                  AND status = 'NEW'
                  AND dismissed = 0
                """,
                (now, slug),
            )
            return self._require_job_in_tx(conn, slug)

    def list_ready_queue(self) -> list[ReadyQueueItem]:
        """Lista vagas em `READY_TO_APPLY` não descartadas, sinalizando `apply_url` duplicada."""
        with self.transaction() as conn:
            cols_sql = _jobs_select_sql(conn)
            rows = conn.execute(
                f"""
                SELECT {cols_sql}
                FROM jobs
                WHERE status = 'READY_TO_APPLY'
                  AND dismissed = 0
                ORDER BY COALESCE(match_score, -1.0) DESC, created_at DESC, slug ASC
                """
            ).fetchall()

            ready_records = [_row_to_job_record(row) for row in rows]
            if not ready_records:
                return []

            non_empty_urls = sorted({rec.apply_url for rec in ready_records if rec.apply_url})
            slugs_by_url: dict[str, list[str]] = {}
            if non_empty_urls:
                placeholders = ", ".join("?" for _ in non_empty_urls)
                url_rows = conn.execute(
                    f"""
                    SELECT apply_url, slug
                    FROM jobs
                    WHERE apply_url IN ({placeholders})
                      AND (
                          status = 'APPLIED'
                          OR (status = 'READY_TO_APPLY' AND dismissed = 0)
                      )
                    ORDER BY slug ASC
                    """,
                    tuple(non_empty_urls),
                ).fetchall()
                for url_row in url_rows:
                    slugs_by_url.setdefault(str(url_row["apply_url"]), []).append(
                        str(url_row["slug"])
                    )

        queue: list[ReadyQueueItem] = []
        for rec in ready_records:
            peers = tuple(
                peer_slug
                for peer_slug in slugs_by_url.get(rec.apply_url, [])
                if peer_slug != rec.slug
            )
            queue.append(
                ReadyQueueItem(
                    slug=rec.slug,
                    company=rec.company,
                    title=rec.title,
                    apply_url=rec.apply_url,
                    rebase_url=rec.rebase_url,
                    salary=rec.salary,
                    hiring_models=rec.hiring_models,
                    published_at=rec.published_at,
                    raw_payload=rec.raw_payload,
                    status=rec.status,
                    match_score=rec.match_score,
                    cv_tex_path=rec.cv_tex_path,
                    cv_pdf_path=rec.cv_pdf_path,
                    cv_sha256=rec.cv_sha256,
                    attempts=rec.attempts,
                    last_error=rec.last_error,
                    dismissed=rec.dismissed,
                    created_at=rec.created_at,
                    cv_generated_at=rec.cv_generated_at,
                    applied_at=rec.applied_at,
                    updated_at=rec.updated_at,
                    stage=rec.stage,
                    stage_updated_at=rec.stage_updated_at,
                    llm_provider=rec.llm_provider,
                    extract_requested_model=rec.extract_requested_model,
                    extract_actual_model=rec.extract_actual_model,
                    synth_requested_model=rec.synth_requested_model,
                    synth_actual_model=rec.synth_actual_model,
                    salary_source=rec.salary_source,
                    salary_country=rec.salary_country,
                    salary_currency=rec.salary_currency,
                    salary_monthly_min=rec.salary_monthly_min,
                    salary_monthly_max=rec.salary_monthly_max,
                    salary_confidence=rec.salary_confidence,
                    salary_rationale=rec.salary_rationale,
                    dismiss_source=rec.dismiss_source,
                    dismiss_reason_code=rec.dismiss_reason_code,
                    cutoff_details_json=rec.cutoff_details_json,
                    job_spec_json=rec.job_spec_json,
                    source=rec.source,
                    external_id=rec.external_id,
                    enriched_at=rec.enriched_at,
                    duplicate_apply_url=bool(peers),
                    duplicate_slugs=peers,
                )
            )
        return queue

    def upsert_external_skeleton(
        self,
        remote: ExternalJobRemote,
        *,
        allow_refresh_ready_closed: bool = False,
        enqueue: bool = True,
        enqueue_http_only: bool = False,
    ) -> ExternalSyncResult:
        """Insere ou atualiza registro-esqueleto externo e fila em transação `BEGIN IMMEDIATE`.

        Preserva dados locais enriquecidos (`description_md`, `location`, `hiring_models`,
        `skills`, `salary_*`, `enriched_at`), decisões manuais e estados `READY_TO_APPLY`/`APPLIED`.
        """
        ext_id = validate_uuid4(remote.id)
        slug = external_slug_from_id(ext_id)
        now = self._now_iso()

        clean_company = strip_nul_bytes(remote.empresa).strip()
        clean_title = strip_nul_bytes(remote.cargo).strip()
        clean_link = (
            strip_nul_bytes(remote.link).strip()
            if remote.link is not None and remote.link.strip()
            else ""
        )
        clean_rebase_url = strip_nul_bytes(remote.url_da_ficha).strip()

        remote_block: dict[str, Any] = {
            "etapa": remote.etapa,
            "desfecho": remote.desfecho,
            "salario_do_processo": remote.salario_do_processo,
            "titulo_do_processo": remote.titulo_do_processo,
            "fixada": remote.fixada,
            "url_da_ficha": clean_rebase_url,
            "proximo_passo": remote.proximo_passo,
            "prazo": remote.prazo,
            "vez": remote.vez,
            "ultima_atividade_em": remote.ultima_atividade_em,
            "historico": remote.historico,
            "contatos": remote.contatos,
        }

        has_applied = remote.has_applied_history()
        remote_stage = remote.resolve_remote_stage()
        is_applied_stage = remote.etapa in ("aplicada", "processo", "oferta") or (
            remote.etapa == "encerrada" and has_applied
        )
        is_closed_unapplied = remote.etapa == "encerrada" and not has_applied

        should_enqueue_url = bool(clean_link) and (
            not enqueue_http_only
            or clean_link.lower().startswith(("http://", "https://"))
        )

        with self.immediate_transaction() as conn:
            cols_sql = _jobs_select_sql(conn)
            existing_row = conn.execute(
                f"SELECT {cols_sql} FROM jobs WHERE external_id = ? OR slug = ? LIMIT 1",
                (ext_id, slug),
            ).fetchone()

            created = existing_row is None
            updated_remote = False
            synced_applied = False
            remote_closed = False
            enqueued = False
            requeued_link_changed = False

            if existing_row is None:
                initial_status = (
                    JobStatus.APPLIED.value if is_applied_stage else JobStatus.NEW.value
                )
                initial_applied_at = now if is_applied_stage else None
                if is_applied_stage:
                    synced_applied = True
                initial_dismissed = 1 if is_closed_unapplied else 0
                initial_dismiss_source = DismissSource.REMOTE.value if is_closed_unapplied else None
                initial_dismiss_reason = (
                    DismissReasonCode.REMOTE_CLOSED.value if is_closed_unapplied else None
                )
                initial_last_error = (
                    "Vaga externa encerrada no Rebase" if is_closed_unapplied else None
                )
                if is_closed_unapplied:
                    remote_closed = True

                skeleton_payload: dict[str, Any] = {
                    "slug": slug,
                    "source": "rebase_external",
                    "external_id": ext_id,
                    "title": clean_title,
                    "company": {"name": clean_company} if clean_company else "",
                    "apply_url": clean_link,
                    "_remote": remote_block,
                }
                conn.execute(
                    """
                    INSERT INTO jobs (
                        slug, company, title, apply_url, rebase_url, salary,
                        hiring_models, published_at, raw_payload, status,
                        attempts, last_error, dismissed, created_at, applied_at,
                        updated_at, stage, stage_updated_at,
                        dismiss_source, dismiss_reason_code,
                        source, external_id, enriched_at
                    ) VALUES (
                        ?, ?, ?, ?, ?, NULL, ?, NULL, ?, ?, 0, ?, ?, ?, ?, ?,
                        ?, ?, ?, ?, 'rebase_external', ?, NULL
                    )
                    """,
                    (
                        slug,
                        clean_company,
                        clean_title,
                        clean_link,
                        clean_rebase_url,
                        json.dumps(["nao-informado"], ensure_ascii=False),
                        json.dumps(skeleton_payload, ensure_ascii=False),
                        initial_status,
                        initial_last_error,
                        initial_dismissed,
                        now,
                        initial_applied_at,
                        now,
                        remote_stage.value if remote_stage is not None else None,
                        now if remote_stage is not None else None,
                        initial_dismiss_source,
                        initial_dismiss_reason,
                        ext_id,
                    ),
                )
            else:
                current = _row_to_job_record(existing_row)
                slug = current.slug
                new_company = clean_company if clean_company else current.company
                new_title = clean_title if clean_title else current.title
                new_apply_url = clean_link if remote.link is not None else ""
                # Se remote.link veio None em edição parcial? `ExternalJobRemote` vem de resposta
                # completa do Rebase (GET/PUT), onde `link: null` representa ausência real de link.
                new_rebase_url = clean_rebase_url if clean_rebase_url else current.rebase_url

                merged_payload = dict(current.raw_payload)
                merged_payload["slug"] = slug
                merged_payload["source"] = "rebase_external"
                merged_payload["external_id"] = ext_id
                if new_company:
                    if isinstance(merged_payload.get("company"), dict):
                        comp_dict = dict(merged_payload["company"])
                        comp_dict["name"] = new_company
                        merged_payload["company"] = comp_dict
                    else:
                        merged_payload["company"] = {"name": new_company}
                if new_title:
                    merged_payload["title"] = new_title
                merged_payload["apply_url"] = new_apply_url
                merged_payload["_remote"] = remote_block

                new_status = current.status.value
                new_applied_at = current.applied_at
                if is_applied_stage and current.status != JobStatus.APPLIED:
                    new_status = JobStatus.APPLIED.value
                    new_applied_at = current.applied_at or now
                    synced_applied = True

                new_stage = current.stage
                new_stage_updated_at = current.stage_updated_at
                if remote_stage is not None:
                    if new_stage is None or (
                        _EXTERNAL_STAGE_ORDER.get(remote_stage, 0)
                        > _EXTERNAL_STAGE_ORDER.get(new_stage, 0)
                    ):
                        new_stage = remote_stage
                        new_stage_updated_at = now

                new_dismissed = current.dismissed
                new_dismiss_source = current.dismiss_source
                new_dismiss_reason = current.dismiss_reason_code
                new_last_error = current.last_error
                if is_closed_unapplied:
                    eligible_close = current.status == JobStatus.NEW or (
                        current.status == JobStatus.READY_TO_APPLY and allow_refresh_ready_closed
                    )
                    if (
                        eligible_close
                        and current.dismiss_source != DismissSource.MANUAL.value
                        and not current.dismissed
                    ):
                        new_dismissed = True
                        new_dismiss_source = DismissSource.REMOTE.value
                        new_dismiss_reason = DismissReasonCode.REMOTE_CLOSED.value
                        new_last_error = "Vaga externa encerrada no Rebase"
                        remote_closed = True

                changed = (
                    new_company != current.company
                    or new_title != current.title
                    or new_apply_url != current.apply_url
                    or new_rebase_url != current.rebase_url
                    or merged_payload != current.raw_payload
                    or new_status != current.status.value
                    or new_stage != current.stage
                    or new_dismissed != current.dismissed
                    or new_dismiss_source != current.dismiss_source
                    or current.source != "rebase_external"
                    or current.external_id != ext_id
                )
                if changed:
                    updated_remote = True
                    conn.execute(
                        """
                        UPDATE jobs
                        SET company = ?,
                            title = ?,
                            apply_url = ?,
                            rebase_url = ?,
                            raw_payload = ?,
                            status = ?,
                            applied_at = ?,
                            stage = ?,
                            stage_updated_at = ?,
                            dismissed = ?,
                            dismiss_source = ?,
                            dismiss_reason_code = ?,
                            last_error = ?,
                            source = 'rebase_external',
                            external_id = ?,
                            updated_at = ?
                        WHERE slug = ?
                        """,
                        (
                            new_company,
                            new_title,
                            new_apply_url,
                            new_rebase_url,
                            json.dumps(merged_payload, ensure_ascii=False),
                            new_status,
                            new_applied_at,
                            new_stage.value if new_stage is not None else None,
                            new_stage_updated_at,
                            1 if new_dismissed else 0,
                            new_dismiss_source,
                            new_dismiss_reason,
                            new_last_error,
                            ext_id,
                            now,
                            slug,
                        ),
                    )

            queue_row = conn.execute(
                "SELECT url, state FROM external_enrichment_queue WHERE job_slug = ?",
                (slug,),
            ).fetchone()
            final_queue_state: str | None = (
                str(queue_row["state"]) if queue_row is not None else None
            )

            if queue_row is None:
                if enqueue and should_enqueue_url:
                    conn.execute(
                        """
                        INSERT INTO external_enrichment_queue (
                            job_slug, url, state, attempts, next_retry_at,
                            collection_method, last_error, updated_at, completed_at,
                            lease_owner, lease_expires_at
                        ) VALUES (?, ?, 'PENDING', 0, NULL, NULL, NULL, ?, NULL, NULL, NULL)
                        """,
                        (slug, clean_link, now),
                    )
                    enqueued = True
                    final_queue_state = "PENDING"
            else:
                old_url = str(queue_row["url"]) if queue_row["url"] is not None else None
                old_state = str(queue_row["state"])
                if clean_link:
                    if old_url != clean_link and enqueue and should_enqueue_url:
                        conn.execute(
                            """
                            UPDATE external_enrichment_queue
                            SET url = ?,
                                state = 'PENDING',
                                attempts = 0,
                                next_retry_at = NULL,
                                last_error = NULL,
                                lease_owner = NULL,
                                lease_expires_at = NULL,
                                updated_at = ?
                            WHERE job_slug = ?
                            """,
                            (clean_link, now, slug),
                        )
                        enqueued = True
                        requeued_link_changed = True
                        final_queue_state = "PENDING"
                else:
                    if old_state == "PENDING":
                        conn.execute(
                            """
                            UPDATE external_enrichment_queue
                            SET url = NULL,
                                state = 'NEEDS_MANUAL',
                                last_error = 'Link removido remotamente; use --jd-file/--jd-stdin.',
                                lease_owner = NULL,
                                lease_expires_at = NULL,
                                updated_at = ?
                            WHERE job_slug = ?
                            """,
                            (now, slug),
                        )
                        final_queue_state = "NEEDS_MANUAL"
                    elif old_url is not None:
                        conn.execute(
                            """
                            UPDATE external_enrichment_queue
                            SET url = NULL,
                                updated_at = ?
                            WHERE job_slug = ?
                            """,
                            (now, slug),
                        )

        return ExternalSyncResult(
            slug=slug,
            external_id=ext_id,
            created=created,
            updated_remote=updated_remote,
            synced_applied=synced_applied,
            remote_closed=remote_closed,
            enqueued=enqueued,
            requeued_link_changed=requeued_link_changed,
            queue_state=final_queue_state,
        )

    def apply_external_enrichment(
        self,
        job_slug: str,
        *,
        enriched_payload: Mapping[str, Any],
        collection_method: CollectionMethod,
        salary_info: SalaryInfo | None = None,
        hiring_models: Sequence[str] | None = None,
        apply_url: str | None = None,
        published_at: str | None = None,
        salary_raw: str | None = None,
        title: str | None = None,
        company: str | None = None,
        url_for_queue: str | None = None,
    ) -> JobRecord:
        """Grava enriquecimento em `jobs` e marca fila `DONE` na mesma transação ACID."""
        now = self._now_iso()
        clean_payload = dict(enriched_payload)
        clean_models = list(hiring_models) if hiring_models else ["nao-informado"]
        clean_url_queue = (
            strip_nul_bytes(url_for_queue).strip()
            if url_for_queue is not None and url_for_queue.strip()
            else None
        )

        with self.immediate_transaction() as conn:
            current = self._require_job_in_tx(conn, job_slug)
            final_company = (
                current.company
                if current.company.strip()
                else strip_nul_bytes(company or "").strip()
            )
            final_title = (
                current.title
                if current.title.strip()
                else strip_nul_bytes(title or "").strip()
            )
            final_apply_url = (
                current.apply_url
                if current.apply_url.strip()
                else strip_nul_bytes(apply_url or "").strip()
            )
            final_published_at = published_at or current.published_at
            final_salary_raw = salary_raw if salary_raw is not None else current.salary

            conn.execute(
                """
                UPDATE jobs
                SET company = ?,
                    title = ?,
                    apply_url = ?,
                    salary = ?,
                    hiring_models = ?,
                    published_at = ?,
                    raw_payload = ?,
                    salary_source = ?,
                    salary_country = ?,
                    salary_currency = ?,
                    salary_monthly_min = ?,
                    salary_monthly_max = ?,
                    salary_confidence = ?,
                    salary_rationale = ?,
                    enriched_at = ?,
                    updated_at = ?
                WHERE slug = ?
                """,
                (
                    final_company,
                    final_title,
                    final_apply_url,
                    final_salary_raw,
                    json.dumps(clean_models, ensure_ascii=False),
                    final_published_at,
                    json.dumps(clean_payload, ensure_ascii=False),
                    salary_info.source if salary_info else None,
                    salary_info.country if salary_info else None,
                    salary_info.currency if salary_info else None,
                    salary_info.monthly_min if salary_info else None,
                    salary_info.monthly_max if salary_info else None,
                    salary_info.confidence if salary_info else None,
                    salary_info.rationale if salary_info else None,
                    now,
                    now,
                    job_slug,
                ),
            )
            conn.execute(
                """
                INSERT INTO external_enrichment_queue (
                    job_slug, url, state, attempts, next_retry_at,
                    collection_method, last_error, updated_at, completed_at,
                    lease_owner, lease_expires_at
                ) VALUES (?, ?, 'DONE', 0, NULL, ?, NULL, ?, ?, NULL, NULL)
                ON CONFLICT(job_slug) DO UPDATE SET
                    url = COALESCE(excluded.url, external_enrichment_queue.url),
                    state = 'DONE',
                    next_retry_at = NULL,
                    collection_method = excluded.collection_method,
                    last_error = NULL,
                    updated_at = excluded.updated_at,
                    completed_at = excluded.completed_at,
                    lease_owner = NULL,
                    lease_expires_at = NULL
                """,
                (
                    job_slug,
                    clean_url_queue,
                    collection_method,
                    now,
                    now,
                ),
            )
            return self._require_job_in_tx(conn, job_slug)

    def mark_applied(self, slug: str, *, allow_from_new: bool = False) -> JobRecord:
        """Transiciona `READY_TO_APPLY` -> `APPLIED` (ou `NEW` -> `APPLIED` se `allow_from_new`)."""
        now = self._now_iso()
        with self.transaction() as conn:
            current = self._require_job_in_tx(conn, slug)
            if current.status == JobStatus.APPLIED:
                raise InvalidStateTransitionError(
                    f"Vaga {slug!r} já se encontra no estado APPLIED."
                )
            if current.status == JobStatus.NEW and not allow_from_new:
                raise InvalidStateTransitionError(
                    f"Transição direta NEW -> APPLIED para {slug!r} exige allow_from_new=True."
                )
            conn.execute(
                """
                UPDATE jobs
                SET status = 'APPLIED',
                    applied_at = ?,
                    updated_at = ?
                WHERE slug = ?
                """,
                (now, now, slug),
            )
            return self._require_job_in_tx(conn, slug)

    def list_jobs(self) -> list[JobRecord]:
        """Lista todas as vagas persistidas em ordem determinística por `slug`."""
        with self.transaction() as conn:
            cols_sql = _jobs_select_sql(conn)
            rows = conn.execute(f"SELECT {cols_sql} FROM jobs ORDER BY slug ASC").fetchall()
        return [_row_to_job_record(row) for row in rows]

    def list_dismissed_jobs(self) -> list[JobRecord]:
        """Lista vagas com `dismissed = 1` em ordem determinística (`updated_at DESC, slug ASC`)."""
        with self.transaction() as conn:
            cols_sql = _jobs_select_sql(conn)
            rows = conn.execute(
                f"""
                SELECT {cols_sql}
                FROM jobs
                WHERE dismissed = 1
                ORDER BY updated_at DESC, slug ASC
                """
            ).fetchall()
        return [_row_to_job_record(row) for row in rows]

    def update_job_stage(
        self,
        slug: str,
        stage: ApplicationStage | None,
        *,
        stage_updated_at: str | None = None,
        promote_to_applied: bool = False,
    ) -> JobRecord:
        """Atualiza projeção ortogonal `jobs.stage` e opcionalmente promove `READY_TO_APPLY`."""
        now = self._now_iso()
        effective_stage_ts = (stage_updated_at or now) if stage is not None else None

        with self.transaction() as conn:
            current = self._require_job_in_tx(conn, slug)
            should_promote = promote_to_applied and current.status == JobStatus.READY_TO_APPLY
            if should_promote:
                conn.execute(
                    """
                    UPDATE jobs
                    SET status = 'APPLIED',
                        applied_at = COALESCE(applied_at, ?),
                        stage = ?,
                        stage_updated_at = ?,
                        updated_at = ?
                    WHERE slug = ?
                    """,
                    (
                        effective_stage_ts or now,
                        stage.value if stage is not None else None,
                        effective_stage_ts,
                        now,
                        slug,
                    ),
                )
            else:
                conn.execute(
                    """
                    UPDATE jobs
                    SET stage = ?,
                        stage_updated_at = ?,
                        updated_at = ?
                    WHERE slug = ?
                    """,
                    (
                        stage.value if stage is not None else None,
                        effective_stage_ts,
                        now,
                        slug,
                    ),
                )
            return self._require_job_in_tx(conn, slug)

    def apply_stage_projections(
        self,
        projections: Mapping[str, tuple[ApplicationStage, str, bool]],
    ) -> dict[str, JobRecord]:
        """Recalcula `jobs.stage` atomicamente a partir das projeções do Event Store.

        Cada entrada mapeia `slug -> (stage, stage_updated_at, promote_to_applied)`.
        Vagas ausentes em `projections` têm `stage` e `stage_updated_at` limpos para `NULL`.
        """
        now = self._now_iso()
        updated: dict[str, JobRecord] = {}
        with self.transaction() as conn:
            conn.execute(
                """
                UPDATE jobs
                SET stage = NULL,
                    stage_updated_at = NULL
                WHERE stage IS NOT NULL OR stage_updated_at IS NOT NULL
                """
            )
            for slug in sorted(projections):
                stage, stage_ts, promote = projections[slug]
                current = self._require_job_in_tx(conn, slug)
                if promote and current.status == JobStatus.READY_TO_APPLY:
                    conn.execute(
                        """
                        UPDATE jobs
                        SET status = 'APPLIED',
                            applied_at = COALESCE(applied_at, ?),
                            stage = ?,
                            stage_updated_at = ?,
                            updated_at = ?
                        WHERE slug = ?
                        """,
                        (stage_ts, stage.value, stage_ts, now, slug),
                    )
                else:
                    conn.execute(
                        """
                        UPDATE jobs
                        SET stage = ?,
                            stage_updated_at = ?,
                            updated_at = ?
                        WHERE slug = ?
                        """,
                        (stage.value, stage_ts, now, slug),
                    )
                updated[slug] = self._require_job_in_tx(conn, slug)
        return updated

    # ------------------------------------------------------------------
    # Event Store de E-mails (`email_sync_state`, `email_messages`, `email_classifications`)
    # ------------------------------------------------------------------

    def get_email_sync_state(self, folder: str) -> EmailSyncStateRecord | None:
        """Retorna o cursor incremental IMAP salvo para `folder`, ou `None`."""
        clean_folder = folder.strip()
        if not clean_folder:
            raise ValueError("O campo 'folder' não pode ser vazio.")
        with self.transaction() as conn:
            row = conn.execute(
                "SELECT * FROM email_sync_state WHERE folder = ?",
                (clean_folder,),
            ).fetchone()
        return _row_to_sync_state(row) if row is not None else None

    def upsert_email_sync_state(
        self,
        folder: str,
        uidvalidity: int | None,
        last_uid: int,
    ) -> EmailSyncStateRecord:
        """Atualiza o cursor incremental IMAP (reseta `last_uid` se `UIDVALIDITY` mudar)."""
        clean_folder = folder.strip()
        if not clean_folder:
            raise ValueError("O campo 'folder' não pode ser vazio.")
        if last_uid < 0:
            raise ValueError("O campo 'last_uid' deve ser >= 0.")
        if uidvalidity is not None and uidvalidity < 0:
            raise ValueError("O campo 'uidvalidity' deve ser >= 0.")

        now = self._now_iso()
        with self.transaction() as conn:
            conn.execute(
                """
                INSERT INTO email_sync_state (folder, uidvalidity, last_uid, last_synced_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(folder) DO UPDATE SET
                    last_uid = CASE
                        WHEN email_sync_state.uidvalidity IS excluded.uidvalidity
                            THEN MAX(email_sync_state.last_uid, excluded.last_uid)
                        ELSE excluded.last_uid
                    END,
                    uidvalidity = excluded.uidvalidity,
                    last_synced_at = excluded.last_synced_at
                """,
                (clean_folder, uidvalidity, last_uid, now),
            )
            row = conn.execute(
                "SELECT * FROM email_sync_state WHERE folder = ?",
                (clean_folder,),
            ).fetchone()
            assert row is not None
            return _row_to_sync_state(row)

    def append_email_message(self, envelope: RawEmailEnvelope) -> bool:
        """Persiste envelope sanitizado imutável em `email_messages` via `INSERT OR IGNORE`.

        Retorna `True` se a mensagem foi inserida agora, ou `False` se `message_id` já existia.
        """
        now = self._now_iso()
        envelope_json = envelope.model_dump_json()
        with self.transaction() as conn:
            cursor = conn.execute(
                """
                INSERT OR IGNORE INTO email_messages (
                    message_id, uid, folder, thread_root_id, in_reply_to,
                    sender, dkim_domain, subject, received_at, raw_sha256,
                    envelope_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    envelope.message_id,
                    envelope.uid,
                    envelope.folder,
                    envelope.thread_root_id,
                    envelope.in_reply_to,
                    envelope.sender,
                    envelope.dkim_domain,
                    envelope.subject,
                    envelope.received_at,
                    envelope.raw_sha256,
                    envelope_json,
                    now,
                ),
            )
            return cursor.rowcount == 1

    def get_email_message(self, message_id: str) -> EmailMessageRecord | None:
        """Busca uma mensagem imutável pelo `message_id`, ou retorna `None`."""
        with self.transaction() as conn:
            row = conn.execute(
                "SELECT * FROM email_messages WHERE message_id = ?",
                (message_id,),
            ).fetchone()
        return _row_to_email_message(row) if row is not None else None

    def list_email_messages(
        self,
        *,
        folder: str | None = None,
        thread_root_id: str | None = None,
        limit: int | None = None,
    ) -> list[EmailMessageRecord]:
        """Lista mensagens persistidas ordenadas por `(received_at, message_id)`."""
        if limit is not None and limit < 0:
            raise ValueError("O parâmetro 'limit' deve ser >= 0.")
        if limit == 0:
            return []

        clauses: list[str] = []
        params: list[Any] = []
        if folder is not None:
            clauses.append("folder = ?")
            params.append(folder)
        if thread_root_id is not None:
            clauses.append("thread_root_id = ?")
            params.append(thread_root_id)

        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        limit_sql = "LIMIT ?" if limit is not None else ""
        if limit is not None:
            params.append(limit)

        with self.transaction() as conn:
            rows = conn.execute(
                f"""
                SELECT *
                FROM email_messages
                {where_sql}
                ORDER BY received_at ASC, message_id ASC
                {limit_sql}
                """,
                tuple(params),
            ).fetchall()
        return [_row_to_email_message(row) for row in rows]

    def find_thread_root_by_message_ids(self, message_ids: Sequence[str]) -> str | None:
        """Procura o `thread_root_id` existente para o primeiro ancestral já salvo no banco."""
        cleaned = [mid.strip() for mid in message_ids if mid and mid.strip()]
        if not cleaned:
            return None

        placeholders = ", ".join("?" for _ in cleaned)
        with self.transaction() as conn:
            rows = conn.execute(
                f"""
                SELECT message_id, thread_root_id
                FROM email_messages
                WHERE message_id IN ({placeholders})
                """,
                tuple(cleaned),
            ).fetchall()

        found = {str(row["message_id"]): str(row["thread_root_id"]) for row in rows}
        for mid in cleaned:
            if mid in found:
                return found[mid]
        return None

    def record_email_classification(
        self,
        message_id: str,
        classification: EmailClassification,
        *,
        application_key: str | None = None,
        job_slug: str | None = None,
        needs_review: bool | None = None,
        synced_remote: bool = False,
    ) -> tuple[EmailClassificationRecord, bool]:
        """Persiste classificação versionada idempotente por `(message_id, classifier_version)`.

        Retorna `(record, inserted)` onde `inserted=False` indica que já havia classificação
        para o mesmo par `(message_id, classifier_version)`.
        """
        effective_app_key = (
            application_key if application_key is not None else classification.application_key
        )
        effective_job_slug = job_slug if job_slug is not None else classification.job_slug
        effective_needs_review = (
            classification.needs_review if needs_review is None else bool(needs_review)
        )
        now = self._now_iso()

        with self.transaction() as conn:
            cursor = conn.execute(
                """
                INSERT OR IGNORE INTO email_classifications (
                    message_id, classifier_source, classifier_version, prompt_sha256,
                    category, confidence, company, role, event_date, next_step,
                    application_key, job_slug, evidence_quote,
                    needs_review, synced_remote, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    message_id,
                    classification.classifier_source,
                    classification.classifier_version,
                    classification.prompt_sha256,
                    classification.category.value,
                    float(classification.confidence),
                    classification.company,
                    classification.role,
                    classification.event_date,
                    classification.next_step,
                    effective_app_key,
                    effective_job_slug,
                    classification.evidence_quote,
                    1 if effective_needs_review else 0,
                    1 if synced_remote else 0,
                    now,
                ),
            )
            inserted = cursor.rowcount == 1
            row = conn.execute(
                """
                SELECT *
                FROM email_classifications
                WHERE message_id = ? AND classifier_version = ?
                """,
                (message_id, classification.classifier_version),
            ).fetchone()
            assert row is not None
            return _row_to_email_classification(row), inserted

    def get_email_classification(
        self,
        message_id: str,
        classifier_version: str,
    ) -> EmailClassificationRecord | None:
        """Busca uma classificação específica por `(message_id, classifier_version)`."""
        with self.transaction() as conn:
            row = conn.execute(
                """
                SELECT *
                FROM email_classifications
                WHERE message_id = ? AND classifier_version = ?
                """,
                (message_id, classifier_version),
            ).fetchone()
        return _row_to_email_classification(row) if row is not None else None

    def list_email_classifications(
        self,
        *,
        message_id: str | None = None,
        classifier_version: str | None = None,
        category: EmailCategory | None = None,
        company: str | None = None,
        unmatched_only: bool = False,
        needs_review_only: bool = False,
        latest_only: bool = False,
        limit: int | None = None,
    ) -> list[EmailClassificationRecord]:
        """Consulta classificações com filtros combináveis e opção de apenas última versão."""
        if limit is not None and limit < 0:
            raise ValueError("O parâmetro 'limit' deve ser >= 0.")
        if limit == 0:
            return []

        clauses: list[str] = []
        params: list[Any] = []

        if latest_only:
            clauses.append(
                """
                ec.id IN (
                    SELECT MAX(id)
                    FROM email_classifications
                    GROUP BY message_id
                )
                """
            )
        if message_id is not None:
            clauses.append("ec.message_id = ?")
            params.append(message_id)
        if classifier_version is not None:
            clauses.append("ec.classifier_version = ?")
            params.append(classifier_version)
        if category is not None:
            clauses.append("ec.category = ?")
            params.append(category.value)
        if company is not None and company.strip():
            clauses.append("LOWER(COALESCE(ec.company, '')) LIKE ?")
            params.append(f"%{company.strip().lower()}%")
        if unmatched_only:
            clauses.append("ec.job_slug IS NULL")
        if needs_review_only:
            clauses.append("ec.needs_review = 1")

        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        limit_sql = "LIMIT ?" if limit is not None else ""
        if limit is not None:
            params.append(limit)

        with self.transaction() as conn:
            rows = conn.execute(
                f"""
                SELECT ec.*
                FROM email_classifications AS ec
                JOIN email_messages AS em ON em.message_id = ec.message_id
                {where_sql}
                ORDER BY em.received_at ASC, ec.id ASC
                {limit_sql}
                """,
                tuple(params),
            ).fetchall()
        return [_row_to_email_classification(row) for row in rows]

    def update_classification_reconciliation(
        self,
        classification_id: int,
        *,
        application_key: str | None,
        job_slug: str | None,
    ) -> EmailClassificationRecord:
        """Atualiza vínculo de reconciliação (`application_key`, `job_slug`) da classificação."""
        with self.transaction() as conn:
            cursor = conn.execute(
                """
                UPDATE email_classifications
                SET application_key = ?,
                    job_slug = ?
                WHERE id = ?
                """,
                (application_key, job_slug, classification_id),
            )
            if cursor.rowcount == 0:
                raise ClassificationNotFoundError(
                    f"Classificação não encontrada: id={classification_id}"
                )
            row = conn.execute(
                "SELECT * FROM email_classifications WHERE id = ?",
                (classification_id,),
            ).fetchone()
            assert row is not None
            return _row_to_email_classification(row)

    def mark_classification_synced_remote(
        self,
        classification_id: int,
    ) -> EmailClassificationRecord:
        """Marca uma classificação como sincronizada com o Rebase (`synced_remote = 1`)."""
        with self.transaction() as conn:
            cursor = conn.execute(
                """
                UPDATE email_classifications
                SET synced_remote = 1
                WHERE id = ?
                """,
                (classification_id,),
            )
            if cursor.rowcount == 0:
                raise ClassificationNotFoundError(
                    f"Classificação não encontrada: id={classification_id}"
                )
            row = conn.execute(
                "SELECT * FROM email_classifications WHERE id = ?",
                (classification_id,),
            ).fetchone()
            assert row is not None
            return _row_to_email_classification(row)

    def find_job_slug_for_thread(self, thread_root_id: str) -> str | None:
        """Retorna `job_slug` já reconciliado em qualquer mensagem da mesma thread."""
        with self.transaction() as conn:
            row = conn.execute(
                """
                SELECT ec.job_slug
                FROM email_classifications AS ec
                JOIN email_messages AS em ON em.message_id = ec.message_id
                WHERE em.thread_root_id = ?
                  AND ec.job_slug IS NOT NULL
                  AND ec.needs_review = 0
                ORDER BY ec.id DESC
                LIMIT 1
                """,
                (thread_root_id,),
            ).fetchone()
        return str(row["job_slug"]) if row is not None else None
