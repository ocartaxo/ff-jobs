"""Testes do Event Store SQLite de e-mails, migração legada, `EmailConfig` e schemas (Etapa 1)."""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from pydantic import ValidationError

from ff_jobs.config import (
    DEFAULT_ATS_DOMAINS,
    EmailConfig,
    load_email_config,
    load_email_credentials,
)
from ff_jobs.db import (
    ClassificationNotFoundError,
    JobRepository,
    JobStatus,
)
from ff_jobs.schemas import (
    ApplicationStage,
    CalendarInvite,
    CompanyFunnelMetrics,
    EmailCategory,
    EmailClassification,
    FunnelMetrics,
    RawEmailEnvelope,
)


class StepClock:
    """Relógio determinístico incremental para testes sem `sleep`."""

    def __init__(self) -> None:
        self._current = datetime(2026, 12, 24, 10, 0, 0, tzinfo=UTC)

    def __call__(self) -> datetime:
        value = self._current
        self._current += timedelta(seconds=15)
        return value


def _make_envelope(
    message_id: str = "<msg-1@greenhouse.io>",
    *,
    uid: int | None = 101,
    folder: str = "INBOX",
    thread_root_id: str | None = None,
    in_reply_to: str | None = None,
    received_at: str = "2026-12-24T09:00:00+00:00",
    raw_sha256: str | None = None,
) -> RawEmailEnvelope:
    return RawEmailEnvelope(
        message_id=message_id,
        uid=uid,
        folder=folder,
        in_reply_to=in_reply_to,
        references=[in_reply_to] if in_reply_to else [],
        thread_root_id=thread_root_id or message_id,
        sender="no-reply@greenhouse.io",
        sender_name="Acme Recruiting",
        recipient="candidate@example.com",
        subject="Thank you for applying to Acme",
        received_at=received_at,
        dkim_domain="Greenhouse.IO",
        return_path="<bounces@greenhouse.io>",
        is_bulk_list=False,
        calendar_invites=[
            CalendarInvite(
                method="request",
                summary="Technical Interview",
                dtstart="2026-12-28T15:00:00Z",
                organizer="recruiter@acme.com",
                status="confirmed",
            )
        ],
        body_sanitized="We received your application for Senior Backend Engineer.",
        raw_sha256=raw_sha256 or ("a" * 64),
    )


def test_email_config_example_yaml_and_precedence(tmp_path: Path) -> None:
    example_cfg = load_email_config(
        Path("config/email.example.yaml"),
        env={},
        require_file=True,
    )
    assert example_cfg.imap_host == "imap.gmail.com"
    assert example_cfg.imap_port == 993
    assert example_cfg.folders == ["INBOX"]
    assert example_cfg.default_since_days == 30
    assert example_cfg.min_confidence == pytest.approx(0.75)
    assert "greenhouse.io" in example_cfg.ats_domains

    # Defaults puros quando arquivo padrão não existe
    defaults_cfg = load_email_config(tmp_path / "missing.yaml", env={})
    assert defaults_cfg.imap_port == 993
    assert defaults_cfg.folders == ["INBOX"]
    assert defaults_cfg.default_since_days == 30
    assert defaults_cfg.min_confidence == pytest.approx(0.75)
    assert tuple(defaults_cfg.ats_domains) == DEFAULT_ATS_DOMAINS

    # Precedência: defaults < YAML < FF_JOBS_EMAIL_* < CLI
    yaml_file = tmp_path / "email.yaml"
    yaml_file.write_text(
        "\n".join(
            [
                'imap_host: "imap.yaml.example"',
                "imap_port: 1993",
                "folders:",
                '  - "INBOX"',
                '  - "Jobs"',
                "default_since_days: 45",
                "min_confidence: 0.80",
                "ats_domains:",
                '  - "Greenhouse.IO"',
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    from_yaml = load_email_config(yaml_file, env={}, require_file=True)
    assert from_yaml.imap_host == "imap.yaml.example"
    assert from_yaml.imap_port == 1993
    assert from_yaml.folders == ["INBOX", "Jobs"]
    assert from_yaml.default_since_days == 45
    assert from_yaml.min_confidence == pytest.approx(0.80)
    assert from_yaml.ats_domains == ["greenhouse.io"]

    env_overrides = {
        "FF_JOBS_EMAIL_IMAP_HOST": "imap.env.example",
        "FF_JOBS_EMAIL_IMAP_PORT": "2993",
        "FF_JOBS_EMAIL_FOLDERS": "INBOX, Recruiting, INBOX",
        "FF_JOBS_EMAIL_DEFAULT_SINCE_DAYS": "60",
        "FF_JOBS_EMAIL_MIN_CONFIDENCE": "0.85",
        "FF_JOBS_EMAIL_ATS_DOMAINS": "lever.co, ASHBYHQ.COM",
    }
    from_env = load_email_config(yaml_file, env=env_overrides, require_file=True)
    assert from_env.imap_host == "imap.env.example"
    assert from_env.imap_port == 2993
    assert from_env.folders == ["INBOX", "Recruiting"]
    assert from_env.default_since_days == 60
    assert from_env.min_confidence == pytest.approx(0.85)
    assert from_env.ats_domains == ["lever.co", "ashbyhq.com"]

    from_cli = load_email_config(
        yaml_file,
        env=env_overrides,
        cli_overrides={
            "imap_host": "imap.cli.example",
            "default_since_days": 14,
            "min_confidence": None,  # None não deve sobrescrever env
        },
        require_file=True,
    )
    assert from_cli.imap_host == "imap.cli.example"
    assert from_cli.imap_port == 2993
    assert from_cli.default_since_days == 14
    assert from_cli.min_confidence == pytest.approx(0.85)


def test_email_config_rejects_credentials_in_yaml_and_reads_env_only(tmp_path: Path) -> None:
    bad_yaml = tmp_path / "email.yaml"
    bad_yaml.write_text('imap_host: "imap.gmail.com"\npassword: "secret"\n', encoding="utf-8")

    with pytest.raises(ValidationError):
        load_email_config(bad_yaml, env={}, require_file=True)

    with pytest.raises(ValueError, match="FF_JOBS_EMAIL_USER"):
        load_email_credentials(env={})

    user, password = load_email_credentials(
        env={"FF_JOBS_EMAIL_USER": "dev@example.com", "FF_JOBS_EMAIL_PASSWORD": "app-password"}
    )
    assert (user, password) == ("dev@example.com", "app-password")


def test_email_schemas_strict_validation_and_immutability() -> None:
    envelope = _make_envelope()
    assert envelope.dkim_domain == "greenhouse.io"
    assert envelope.calendar_invites[0].method == "REQUEST"
    assert envelope.calendar_invites[0].status == "CONFIRMED"

    # thread_root_id assume message_id quando omitido
    root_default = RawEmailEnvelope(
        message_id="<solo@example.com>",
        sender="hr@example.com",
        received_at="2026-12-24T10:00:00Z",
        raw_sha256="B" * 64,
    )
    assert root_default.thread_root_id == "<solo@example.com>"
    assert root_default.raw_sha256 == "b" * 64

    with pytest.raises(ValidationError):
        RawEmailEnvelope(
            message_id="<bad@example.com>",
            sender="hr@example.com",
            received_at="2026-12-24T10:00:00Z",
            raw_sha256="not-a-sha256",
        )

    with pytest.raises(ValidationError):
        EmailConfig(imap_host="imap.test", unknown_key="nope")  # type: ignore[call-arg]

    classification = EmailClassification(
        category=EmailCategory.INTERVIEW,
        classifier_source="llm",
        classifier_version="llm-v1",
        evidence_quote="We would like to invite you for a technical interview",
        confidence=0.92,
        company="Acme",
        role="Senior Backend Engineer",
        event_date="2026-12-28T15:00:00Z",
        next_step="Confirm slot",
        prompt_sha256="c" * 64,
    )
    with pytest.raises(ValidationError):
        classification.confidence = 0.5  # type: ignore[misc]

    metrics = FunnelMetrics(
        total_applications=10,
        total_responses=5,
        total_interviews=3,
        total_offers=1,
        rejection_count=4,
        ghosted_count=2,
        response_rate=0.5,
        interview_rate=0.3,
        offer_rate=0.1,
        rejection_rate=0.4,
        median_days_to_response=3.5,
        median_days_to_rejection=7.0,
        by_company=[CompanyFunnelMetrics(company="Acme", applications=2, rejections=1)],
    )
    assert metrics.rejection_count == 4
    assert metrics.by_company[0].company == "Acme"


def test_idempotent_migration_on_legacy_database(tmp_path: Path) -> None:
    db_file = tmp_path / "legacy_jobs.db"

    # Cria banco legado sem `stage`, `stage_updated_at` e sem tabelas `email_*`
    legacy_conn = sqlite3.connect(db_file)
    try:
        legacy_conn.executescript(
            """
            CREATE TABLE jobs (
                slug TEXT PRIMARY KEY CHECK (length(trim(slug)) > 0),
                company TEXT NOT NULL DEFAULT '',
                title TEXT NOT NULL DEFAULT '',
                apply_url TEXT NOT NULL DEFAULT '',
                rebase_url TEXT NOT NULL DEFAULT '',
                salary TEXT,
                hiring_models TEXT NOT NULL DEFAULT '[]',
                published_at TEXT,
                raw_payload TEXT NOT NULL DEFAULT '{}',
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
                updated_at TEXT NOT NULL
            );
            INSERT INTO jobs (
                slug, company, title, apply_url, status, created_at, updated_at
            ) VALUES (
                'legacy-applied-job', 'LegacyCorp', 'Staff Engineer',
                'https://legacy.example/jobs/1', 'APPLIED',
                '2026-12-01T10:00:00Z', '2026-12-01T10:00:00Z'
            );
            """
        )
        legacy_conn.commit()
    finally:
        legacy_conn.close()

    # Abre via JobRepository (migra automaticamente) e reexecuta migrate() (idempotente)
    repo = JobRepository(db_file, clock=StepClock())
    repo.migrate()

    legacy_job = repo.get_job("legacy-applied-job")
    assert legacy_job is not None
    assert legacy_job.status == JobStatus.APPLIED
    assert legacy_job.stage is None
    assert legacy_job.stage_updated_at is None

    with repo.transaction() as conn:
        job_cols = {row["name"] for row in conn.execute("PRAGMA table_info('jobs');").fetchall()}
        assert {"stage", "stage_updated_at"}.issubset(job_cols)

        tables = {
            row["name"]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table';"
            ).fetchall()
        }
        assert {"jobs", "email_sync_state", "email_messages", "email_classifications"}.issubset(
            tables
        )

        job_indexes = {
            row["name"] for row in conn.execute("PRAGMA index_list('jobs');").fetchall()
        }
        msg_indexes = {
            row["name"] for row in conn.execute("PRAGMA index_list('email_messages');").fetchall()
        }
        cls_indexes = {
            row["name"]
            for row in conn.execute("PRAGMA index_list('email_classifications');").fetchall()
        }

    assert {"idx_jobs_status_dismissed", "idx_jobs_apply_url", "idx_jobs_stage"}.issubset(
        job_indexes
    )
    assert {
        "idx_email_messages_thread_root",
        "idx_email_messages_received_at",
        "idx_email_messages_folder_uid",
        "idx_email_messages_dkim_domain",
    }.issubset(msg_indexes)
    assert {
        "idx_email_classifications_message_id",
        "idx_email_classifications_category",
        "idx_email_classifications_application_key",
        "idx_email_classifications_job_slug",
        "idx_email_classifications_needs_review",
    }.issubset(cls_indexes)

    # Restrições CHECK em `jobs.status` e `jobs.stage` continuam ativas pós-migração legada
    with pytest.raises(sqlite3.IntegrityError):
        with repo.transaction() as conn:
            conn.execute(
                "UPDATE jobs SET status = 'INTERVIEW' WHERE slug = ?",
                ("legacy-applied-job",),
            )

    with pytest.raises(sqlite3.IntegrityError):
        with repo.transaction() as conn:
            conn.execute(
                "UPDATE jobs SET stage = 'INVALID_STAGE' WHERE slug = ?",
                ("legacy-applied-job",),
            )

    updated = repo.update_job_stage("legacy-applied-job", ApplicationStage.INTERVIEW)
    assert updated.status == JobStatus.APPLIED
    assert updated.stage == ApplicationStage.INTERVIEW
    assert updated.stage_updated_at is not None


def test_event_store_uniqueness_foreign_keys_and_idempotent_ops(tmp_path: Path) -> None:
    repo = JobRepository(tmp_path / "events.db", clock=StepClock())

    # 1. Sync state cursor: monotônico no mesmo UIDVALIDITY e reseta na troca de UIDVALIDITY
    assert repo.get_email_sync_state("INBOX") is None
    s1 = repo.upsert_email_sync_state("INBOX", uidvalidity=42, last_uid=150)
    assert s1.uidvalidity == 42
    assert s1.last_uid == 150

    s2 = repo.upsert_email_sync_state("INBOX", uidvalidity=42, last_uid=120)
    assert s2.last_uid == 150  # não regride dentro do mesmo UIDVALIDITY

    s3 = repo.upsert_email_sync_state("INBOX", uidvalidity=99, last_uid=10)
    assert s3.uidvalidity == 99
    assert s3.last_uid == 10  # reseta quando UIDVALIDITY muda

    # 2. Mensagens imutáveis (append_email_message)
    env_root = _make_envelope("<root@acme.com>", uid=10, received_at="2026-12-20T10:00:00Z")
    env_reply = _make_envelope(
        "<reply@acme.com>",
        uid=11,
        thread_root_id="<root@acme.com>",
        in_reply_to="<root@acme.com>",
        received_at="2026-12-21T10:00:00Z",
        raw_sha256="b" * 64,
    )
    assert repo.append_email_message(env_root) is True
    assert repo.append_email_message(env_root) is False  # idempotente
    assert repo.append_email_message(env_reply) is True

    stored = repo.get_email_message("<root@acme.com>")
    assert stored is not None
    assert stored.parse_envelope() == env_root
    assert repo.find_thread_root_by_message_ids(["<unknown@x>", "<reply@acme.com>"]) == (
        "<root@acme.com>"
    )

    # 3. Classificações versionadas + unicidade (message_id, classifier_version) + FKs
    repo.upsert_new_job("backend-acme", "Acme", "Senior Backend Engineer", "https://acme.com/1")
    repo.mark_ready_to_apply("backend-acme", 0.90, "a.tex", "a.pdf", "f" * 64)

    cls_v1 = EmailClassification(
        category=EmailCategory.APPLICATION_SENT,
        classifier_source="deterministic",
        classifier_version="det-v1",
        evidence_quote="We received your application",
        confidence=0.95,
        company="Acme",
        role="Senior Backend Engineer",
    )
    rec1, inserted1 = repo.record_email_classification(
        "<root@acme.com>",
        cls_v1,
        application_key="job:backend-acme",
        job_slug="backend-acme",
    )
    assert inserted1 is True
    assert rec1.job_slug == "backend-acme"
    assert rec1.needs_review is False
    assert rec1.synced_remote is False

    # Reenvio da mesma dupla (message_id, classifier_version) é idempotente
    rec1_dup, inserted_dup = repo.record_email_classification(
        "<root@acme.com>",
        cls_v1,
        application_key="job:backend-acme",
        job_slug="backend-acme",
    )
    assert inserted_dup is False
    assert rec1_dup.id == rec1.id

    # INSERT SQL direto com mesma (message_id, classifier_version) viola UNIQUE
    with pytest.raises(sqlite3.IntegrityError):
        with repo.transaction() as conn:
            conn.execute(
                """
                INSERT INTO email_classifications (
                    message_id, classifier_source, classifier_version, category,
                    confidence, evidence_quote, needs_review, synced_remote, created_at
                ) VALUES (
                    '<root@acme.com>', 'deterministic', 'det-v1', 'APPLICATION_SENT',
                    0.95, 'dup', 0, 0, '2026-12-24T10:00:00Z'
                )
                """
            )

    # Nova versão do classificador para o mesmo message_id é permitida
    cls_v2 = EmailClassification(
        category=EmailCategory.INTERVIEW,
        classifier_source="llm",
        classifier_version="llm-v2",
        evidence_quote="Technical interview scheduled",
        confidence=0.88,
        company="Acme",
        role="Senior Backend Engineer",
        prompt_sha256="d" * 64,
    )
    rec2, inserted2 = repo.record_email_classification(
        "<root@acme.com>",
        cls_v2,
        application_key="job:backend-acme",
        job_slug="backend-acme",
    )
    assert inserted2 is True
    assert rec2.id > rec1.id

    # FK de message_id rejeita mensagem inexistente
    with pytest.raises(sqlite3.IntegrityError):
        repo.record_email_classification("<missing@acme.com>", cls_v1)

    # FK de job_slug rejeita slug inexistente
    with pytest.raises(sqlite3.IntegrityError):
        repo.record_email_classification("<reply@acme.com>", cls_v1, job_slug="slug-fantasma")

    # latest_only retorna apenas a classificação mais recente por message_id
    latest = repo.list_email_classifications(latest_only=True)
    assert [item.id for item in latest] == [rec2.id]
    assert repo.find_job_slug_for_thread("<root@acme.com>") == "backend-acme"

    # Reconciliação e marcação synced_remote
    updated_rec = repo.mark_classification_synced_remote(rec2.id)
    assert updated_rec.synced_remote is True

    with pytest.raises(ClassificationNotFoundError):
        repo.mark_classification_synced_remote(999999)

    # Projeção atômica de stage promove READY_TO_APPLY -> APPLIED quando solicitado
    projected = repo.apply_stage_projections(
        {
            "backend-acme": (
                ApplicationStage.INTERVIEW,
                "2026-12-21T10:00:00Z",
                True,
            )
        }
    )
    assert projected["backend-acme"].status == JobStatus.APPLIED
    assert projected["backend-acme"].stage == ApplicationStage.INTERVIEW
    assert projected["backend-acme"].stage_updated_at == "2026-12-21T10:00:00Z"
    assert projected["backend-acme"].applied_at == "2026-12-21T10:00:00Z"

    # Replay vazio limpa projeções de stage mantendo status intacto
    repo.apply_stage_projections({})
    cleared = repo.get_job("backend-acme")
    assert cleared is not None
    assert cleared.status == JobStatus.APPLIED
    assert cleared.stage is None
    assert cleared.stage_updated_at is None
