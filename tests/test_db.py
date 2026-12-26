"""Testes automatizados da camada SQLite e máquina de estados (`src/ff_jobs/db.py`)."""

from __future__ import annotations

import shutil
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from ff_jobs.db import (
    InvalidStateTransitionError,
    JobNotFoundError,
    JobRepository,
    JobStatus,
)
from ff_jobs.schemas import (
    DismissReasonCode,
    DismissSource,
    EvidenceGraph,
    EvidenceItem,
    JobSpec,
    SalaryInfo,
)
from ff_jobs.verify import VerificationReport


class StepClock:
    """Relógio determinístico incremental para testes sem `sleep`."""

    def __init__(self) -> None:
        self._current = datetime(2026, 12, 23, 12, 0, 0, tzinfo=UTC)

    def __call__(self) -> datetime:
        value = self._current
        self._current += timedelta(seconds=10)
        return value


@pytest.fixture()
def repo(tmp_path: Path) -> JobRepository:
    return JobRepository(tmp_path / "state.db", clock=StepClock())


def test_idempotent_migration_wal_and_indexes(tmp_path: Path) -> None:
    db_file = tmp_path / "nested" / "jobs.db"
    repository = JobRepository(db_file)
    repository.migrate()  # segunda chamada deve ser 100% idempotente

    with repository.transaction() as conn:
        journal_mode = conn.execute("PRAGMA journal_mode;").fetchone()[0]
        foreign_keys = conn.execute("PRAGMA foreign_keys;").fetchone()[0]
        indexes = {
            row["name"]
            for row in conn.execute("PRAGMA index_list('jobs');").fetchall()
        }

    assert str(journal_mode).lower() == "wal"
    assert foreign_keys == 1
    assert "idx_jobs_status_dismissed" in indexes
    assert "idx_jobs_apply_url" in indexes


def test_status_check_constraint_rejects_invalid_status(repo: JobRepository) -> None:
    repo.upsert_new_job(
        slug="backend-python-acme",
        company="Acme",
        title="Senior Backend Engineer",
        apply_url="https://jobs.acme.com/1",
    )

    with pytest.raises(sqlite3.IntegrityError):
        with repo.transaction() as conn:
            conn.execute(
                "UPDATE jobs SET status = 'FAILED' WHERE slug = ?",
                ("backend-python-acme",),
            )

    with pytest.raises(sqlite3.IntegrityError):
        with repo.transaction() as conn:
            conn.execute(
                """
                INSERT INTO jobs (
                    slug, company, title, apply_url, status, created_at, updated_at
                ) VALUES (
                    'bad-status', 'X', 'Y', 'https://x', 'DISMISSED', '2026-01-01', '2026-01-01'
                )
                """
            )

    job = repo.get_job("backend-python-acme")
    assert job is not None
    assert job.status == JobStatus.NEW


def test_full_valid_lifecycle_new_to_ready_to_applied(repo: JobRepository) -> None:
    inserted = repo.upsert_new_job(
        slug="staff-go-fintech",
        company="FintechX",
        title="Staff Go Engineer",
        apply_url="https://boards.greenhouse.io/fintechx/jobs/42",
        rebase_url="https://rebasedev.com.br/jobs/staff-go-fintech",
        salary="R$ 25.000 - R$ 30.000",
        hiring_models=["pj", "eor"],
        published_at="2026-12-22",
        raw_payload={"id": 42, "skills": ["go", "kafka"]},
    )
    assert inserted is True

    initial = repo.get_job("staff-go-fintech")
    assert initial is not None
    assert initial.status == JobStatus.NEW
    assert initial.attempts == 0
    assert initial.dismissed is False
    assert initial.hiring_models == ("pj", "eor")
    assert initial.raw_payload == {"id": 42, "skills": ["go", "kafka"]}

    failed_once = repo.record_build_failure("staff-go-fintech", "Overfull \\hbox (2.4pt)")
    assert failed_once.status == JobStatus.NEW
    assert failed_once.attempts == 1
    assert failed_once.last_error == "Overfull \\hbox (2.4pt)"

    ready = repo.mark_ready_to_apply(
        slug="staff-go-fintech",
        match_score=0.88,
        tex_path="output/staff-go-fintech/cv_staff-go-fintech.tex",
        pdf_path="output/staff-go-fintech/cv_staff-go-fintech.pdf",
        sha256="a" * 64,
    )
    assert ready.status == JobStatus.READY_TO_APPLY
    assert ready.match_score == pytest.approx(0.88)
    assert ready.cv_pdf_path == "output/staff-go-fintech/cv_staff-go-fintech.pdf"
    assert ready.cv_sha256 == "a" * 64
    assert ready.cv_generated_at is not None
    assert ready.last_error is None

    applied = repo.mark_applied("staff-go-fintech")
    assert applied.status == JobStatus.APPLIED
    assert applied.applied_at is not None


def test_upsert_idempotency_and_no_state_regression(repo: JobRepository) -> None:
    assert repo.upsert_new_job(
        slug="senior-rust",
        company="RustCorp",
        title="Senior Rust Dev",
        apply_url="https://rustcorp.dev/apply/1",
    )
    # Segunda chamada com o mesmo slug é ignorada
    assert not repo.upsert_new_job(
        slug="senior-rust",
        company="OutraEmpresa",
        title="OutroCargo",
        apply_url="https://rustcorp.dev/apply/999",
    )

    repo.mark_ready_to_apply(
        slug="senior-rust",
        match_score=0.91,
        tex_path="output/senior-rust/cv.tex",
        pdf_path="output/senior-rust/cv.pdf",
        sha256="b" * 64,
    )

    # upsert_new_job nunca regride READY_TO_APPLY para NEW
    assert not repo.upsert_new_job(
        slug="senior-rust",
        company="RustCorp",
        title="Senior Rust Dev",
        apply_url="https://rustcorp.dev/apply/1",
    )
    after_ready = repo.get_job("senior-rust")
    assert after_ready is not None
    assert after_ready.status == JobStatus.READY_TO_APPLY
    assert after_ready.company == "RustCorp"

    # Não permite falha de build nem novo mark_ready_to_apply regredindo/repetindo fora de NEW
    with pytest.raises(InvalidStateTransitionError):
        repo.record_build_failure("senior-rust", "erro tardio")
    with pytest.raises(InvalidStateTransitionError):
        repo.mark_ready_to_apply("senior-rust", 0.5, "a.tex", "a.pdf", "c" * 64)

    repo.mark_applied("senior-rust")

    # upsert_new_job e transições anteriores nunca regridem APPLIED
    assert not repo.upsert_new_job(
        slug="senior-rust",
        company="RustCorp",
        title="Senior Rust Dev",
        apply_url="https://rustcorp.dev/apply/1",
    )
    with pytest.raises(InvalidStateTransitionError):
        repo.mark_ready_to_apply("senior-rust", 0.95, "a.tex", "a.pdf", "d" * 64)
    with pytest.raises(InvalidStateTransitionError):
        repo.record_build_failure("senior-rust", "erro após aplicar")
    with pytest.raises(InvalidStateTransitionError):
        repo.mark_applied("senior-rust")

    final_job = repo.get_job("senior-rust")
    assert final_job is not None
    assert final_job.status == JobStatus.APPLIED


def test_sync_already_applied_inserts_or_advances_idempotently(repo: JobRepository) -> None:
    # Vaga que ainda não existia localmente entra direto em APPLIED
    direct = repo.sync_already_applied("vaga-remota-em-processo")
    assert direct.status == JobStatus.APPLIED
    assert direct.applied_at is not None
    first_applied_at = direct.applied_at

    # Nova sincronização preserva applied_at original e preenche metadados vazios se fornecidos
    synced_again = repo.sync_already_applied(
        "vaga-remota-em-processo",
        company="CloudBR",
        title="Principal Engineer",
        apply_url="https://cloudbr.io/jobs/1",
    )
    assert synced_again.status == JobStatus.APPLIED
    assert synced_again.applied_at == first_applied_at
    assert synced_again.company == "CloudBR"

    # Vaga existente em NEW avança para APPLIED
    repo.upsert_new_job("vaga-local-new", "EmpresaA", "Dev", "https://a.com/1")
    advanced = repo.sync_already_applied("vaga-local-new")
    assert advanced.status == JobStatus.APPLIED
    assert advanced.applied_at is not None


def test_mark_applied_explicit_validation_from_new_and_missing_slug(repo: JobRepository) -> None:
    repo.upsert_new_job("vaga-new", "Acme", "Backend", "https://acme.com/new")

    with pytest.raises(InvalidStateTransitionError):
        repo.mark_applied("vaga-new")

    explicit = repo.mark_applied("vaga-new", allow_from_new=True)
    assert explicit.status == JobStatus.APPLIED
    assert explicit.applied_at is not None

    with pytest.raises(JobNotFoundError):
        repo.mark_applied("slug-inexistente")


def test_pending_for_build_respects_attempts_dismissed_and_limit(repo: JobRepository) -> None:
    for idx in range(1, 5):
        repo.upsert_new_job(
            slug=f"job-{idx}",
            company="Corp",
            title=f"Role {idx}",
            apply_url=f"https://corp.test/{idx}",
        )

    # job-1 esgota 3 tentativas
    for attempt in range(3):
        repo.record_build_failure("job-1", f"falha {attempt + 1}")

    # job-2 é descartada (preservando status NEW e salvando match_score)
    dismissed_job = repo.mark_dismissed(
        "job-2",
        reason="Hard blocker: visto obrigatório",
        match_score=0.47,
    )
    assert dismissed_job.dismissed is True
    assert dismissed_job.status == JobStatus.NEW
    assert dismissed_job.match_score == pytest.approx(0.47)
    assert dismissed_job.last_error == "Hard blocker: visto obrigatório"

    pending = repo.list_pending_for_build(limit=10, max_attempts=3)
    assert [job.slug for job in pending] == ["job-3", "job-4"]

    # reopen_dismissed devolve a vaga à fila elegível limpando last_error
    reopened = repo.reopen_dismissed("job-2")
    assert reopened.dismissed is False
    assert reopened.last_error is None
    assert [job.slug for job in repo.list_pending_for_build(limit=10, max_attempts=3)] == [
        "job-2",
        "job-3",
        "job-4",
    ]
    repo.mark_dismissed("job-2", reason="Hard blocker: visto obrigatório")

    limited = repo.list_pending_for_build(limit=1, max_attempts=3)
    assert [job.slug for job in limited] == ["job-3"]


def test_ready_queue_ordering_dismissal_and_duplicate_apply_url_detection(
    repo: JobRepository,
) -> None:
    shared_url = "https://jobs.lever.co/shared/123"

    repo.upsert_new_job("dup-older", "Acme", "Backend 1", shared_url)
    repo.upsert_new_job("dup-newer", "Acme", "Backend 2", shared_url)
    repo.upsert_new_job("top-unique", "Beta", "Staff Eng", "https://jobs.lever.co/beta/999")
    repo.upsert_new_job("dismissed-ready", "Gamma", "Eng", "https://jobs.lever.co/gamma/1")
    repo.upsert_new_job("already-applied-peer", "Delta", "Eng", "https://jobs.lever.co/delta/7")
    repo.upsert_new_job("ready-with-applied-peer", "Delta", "Eng II", "https://jobs.lever.co/delta/7")

    repo.mark_ready_to_apply("dup-older", 0.80, "t1.tex", "p1.pdf", "1" * 64)
    repo.mark_ready_to_apply("dup-newer", 0.80, "t2.tex", "p2.pdf", "2" * 64)
    repo.mark_ready_to_apply("top-unique", 0.95, "t3.tex", "p3.pdf", "3" * 64)
    repo.mark_ready_to_apply("dismissed-ready", 0.99, "t4.tex", "p4.pdf", "4" * 64)
    repo.mark_dismissed("dismissed-ready", reason="Descartada manualmente")

    repo.sync_already_applied("already-applied-peer")
    repo.mark_ready_to_apply("ready-with-applied-peer", 0.70, "t5.tex", "p5.pdf", "5" * 64)

    queue = repo.list_ready_queue()
    # Ordenado por match_score DESC, created_at DESC (dup-newer foi criada depois de dup-older)
    assert [item.slug for item in queue] == [
        "top-unique",
        "dup-newer",
        "dup-older",
        "ready-with-applied-peer",
    ]

    by_slug = {item.slug: item for item in queue}
    assert by_slug["top-unique"].duplicate_apply_url is False
    assert by_slug["top-unique"].duplicate_slugs == ()

    assert by_slug["dup-newer"].duplicate_apply_url is True
    assert by_slug["dup-newer"].duplicate_slugs == ("dup-older",)
    assert by_slug["dup-older"].duplicate_apply_url is True
    assert by_slug["dup-older"].duplicate_slugs == ("dup-newer",)

    assert by_slug["ready-with-applied-peer"].duplicate_apply_url is True
    assert by_slug["ready-with-applied-peer"].duplicate_slugs == ("already-applied-peer",)


def test_in_memory_repository_support() -> None:
    mem_repo = JobRepository(":memory:")
    try:
        assert mem_repo.upsert_new_job("mem-1", "Co", "Dev", "https://co.test/1")
        job = mem_repo.get_job("mem-1")
        assert job is not None
        assert job.status == JobStatus.NEW
    finally:
        mem_repo.close()


def test_legacy_db_snapshot_migration_and_rollback_tolerance_for_model_tracking(
    tmp_path: Path,
) -> None:
    db_file = tmp_path / "legacy_v0_1_0.db"
    raw_conn = sqlite3.connect(db_file)
    try:
        raw_conn.executescript(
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
                slug, company, title, apply_url, status, match_score,
                cv_tex_path, cv_pdf_path, cv_sha256, created_at, updated_at
            ) VALUES (
                'legacy-ready-job', 'LegacyCo', 'Senior Backend',
                'https://legacy.test/1', 'READY_TO_APPLY', 0.91,
                'output/legacy/cv.tex', 'output/legacy/cv.pdf',
                'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa',
                '2026-12-20T10:00:00+00:00', '2026-12-20T10:05:00+00:00'
            );
            """
        )
    finally:
        raw_conn.close()

    # 1. Leitura sem auto_migrate (simula acesso somente-leitura sobre DB legado não migrado)
    ro_repo = JobRepository(db_file, auto_migrate=False)
    pre_mig = ro_repo.get_job("legacy-ready-job")
    assert pre_mig is not None
    assert pre_mig.status == JobStatus.READY_TO_APPLY
    assert pre_mig.llm_provider is None
    assert pre_mig.extract_actual_model is None
    assert pre_mig.synth_actual_model is None

    # 2. Migração idempotente (2x) preserva dados legados e CHECK de status
    migrated_repo = JobRepository(db_file, clock=StepClock())
    migrated_repo.migrate()

    with migrated_repo.transaction() as conn:
        integrity = conn.execute("PRAGMA integrity_check;").fetchone()[0]
        assert integrity == "ok"
        cols = {
            str(r["name"]) for r in conn.execute("PRAGMA table_info('jobs');").fetchall()
        }
        assert {
            "llm_provider",
            "extract_requested_model",
            "extract_actual_model",
            "synth_requested_model",
            "synth_actual_model",
        } <= cols
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("UPDATE jobs SET status = 'INVALID' WHERE slug = 'legacy-ready-job'")

        # 3. Tolerância a rollback: coluna futura desconhecida não quebra SELECT/INSERT/UPDATE
        conn.execute("ALTER TABLE jobs ADD COLUMN future_rollback_col TEXT DEFAULT 'v99'")

    legacy_after = migrated_repo.get_job("legacy-ready-job")
    assert legacy_after is not None
    assert legacy_after.match_score == pytest.approx(0.91)
    assert legacy_after.llm_provider is None

    assert migrated_repo.upsert_new_job("new-tracked", "Acme", "Staff Eng", "https://acme.test/9")
    tracked_ready = migrated_repo.mark_ready_to_apply(
        "new-tracked",
        0.95,
        "output/new-tracked/cv.tex",
        "output/new-tracked/cv.pdf",
        "b" * 64,
        llm_provider="gemini",
        extract_requested_model="gemini-4-neon",
        extract_actual_model="gemini-4-carbon",
        synth_requested_model="gemini-4-neon",
        synth_actual_model="gemini-4-carbon",
    )
    assert tracked_ready.llm_provider == "gemini"
    assert tracked_ready.extract_requested_model == "gemini-4-neon"
    assert tracked_ready.extract_actual_model == "gemini-4-carbon"
    assert tracked_ready.synth_requested_model == "gemini-4-neon"
    assert tracked_ready.synth_actual_model == "gemini-4-carbon"

    queue_items = {item.slug: item for item in migrated_repo.list_ready_queue()}
    assert queue_items["new-tracked"].synth_actual_model == "gemini-4-carbon"
    assert queue_items["legacy-ready-job"].synth_actual_model is None

    # 4. Leitura retrocompatível de verification_report.json legado (sem chave llm_usage)
    legacy_report = VerificationReport.from_json_dict(
        {
            "passed": True,
            "passed_gates": 5,
            "total_gates": 5,
            "sha256": {"cv_pdf": "c" * 64},
            "gates": [{"gate": 1, "name": "Grounding & Comprimento", "passed": True, "errors": []}],
        }
    )
    assert legacy_report.passed is True
    assert legacy_report.llm_usage is None


def test_legacy_db_migration_persists_orthogonal_salary_columns(tmp_path: Path) -> None:
    db_file = tmp_path / "legacy_pre_salary.db"
    raw_conn = sqlite3.connect(db_file)
    try:
        raw_conn.executescript(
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
            INSERT INTO jobs (slug, company, title, apply_url, status, created_at, updated_at)
            VALUES (
                'old-job', 'OldCo', 'Dev', 'https://old.test',
                'NEW', '2026-12-20', '2026-12-20'
            );
            """
        )
    finally:
        raw_conn.close()

    # Leitura sem migração funciona via projeção NULL AS <col>
    ro_repo = JobRepository(db_file, auto_migrate=False)
    pre_job = ro_repo.get_job("old-job")
    assert pre_job is not None
    assert pre_job.salary_source is None
    assert pre_job.format_monthly_salary() == "-"

    repo = JobRepository(db_file, clock=StepClock())
    repo.migrate()  # idempotente

    sal = SalaryInfo(
        source="announced",
        country="DE",
        currency="EUR",
        monthly_min=6000.0,
        monthly_max=7500.0,
        original_period="yearly",
        confidence=0.92,
        rationale="Anunciado €72k-90k/ano ÷ 12",
        hiring_model_context="pj",
    )
    ready = repo.mark_ready_to_apply(
        "old-job",
        0.90,
        "output/old-job/cv.tex",
        "output/old-job/cv.pdf",
        "f" * 64,
        salary_info=sal,
    )
    assert ready.salary_source == "announced"
    assert ready.salary_country == "DE"
    assert ready.salary_currency == "EUR"
    assert ready.salary_monthly_min == pytest.approx(6000.0)
    assert ready.salary_monthly_max == pytest.approx(7500.0)
    assert ready.format_monthly_salary() == "EUR 6,000–7,500/mês (DE, anunciado)"

    with pytest.raises(sqlite3.IntegrityError):
        with repo.transaction() as conn:
            conn.execute("UPDATE jobs SET salary_source = 'bogus' WHERE slug = 'old-job'")


def test_structured_dismiss_audit_migration_on_snapshot_and_checks(tmp_path: Path) -> None:
    db_file = tmp_path / "snapshot_post_cycle1.db"
    raw_conn = sqlite3.connect(db_file)
    try:
        raw_conn.executescript(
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
                updated_at TEXT NOT NULL,
                stage TEXT,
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
                salary_rationale TEXT
            );
            INSERT INTO jobs (
                slug, company, title, apply_url, status, match_score,
                dismissed, last_error, created_at, updated_at,
                llm_provider, extract_actual_model, salary_source, salary_currency
            ) VALUES (
                'legacy-dismissed-job', 'LegacyCo', 'Sr Engineer',
                'https://legacy.test/dismissed', 'NEW', 0.50,
                1, 'Cobertura de must_haves insuficiente: 0.50 < 0.60 (missing: Go)',
                '2026-12-20T10:00:00+00:00', '2026-12-20T10:05:00+00:00',
                'gemini', 'gemini-4-carbon', 'announced', 'USD'
            );
            """
        )
    finally:
        raw_conn.close()

    # Leitura pré-migração tolera ausência das 4 colunas de auditoria
    ro_repo = JobRepository(db_file, auto_migrate=False)
    pre_mig = ro_repo.get_job("legacy-dismissed-job")
    assert pre_mig is not None
    assert pre_mig.dismissed is True
    assert pre_mig.dismiss_source is None
    assert pre_mig.dismiss_reason_code is None
    assert pre_mig.cutoff_details_json is None
    assert pre_mig.job_spec_json is None

    # Migração idempotente (2x)
    repo = JobRepository(db_file, clock=StepClock())
    repo.migrate()

    with repo.transaction() as conn:
        assert conn.execute("PRAGMA integrity_check;").fetchone()[0] == "ok"
        cols = {str(r["name"]) for r in conn.execute("PRAGMA table_info('jobs');").fetchall()}
        assert {
            "dismiss_source",
            "dismiss_reason_code",
            "cutoff_details_json",
            "job_spec_json",
        } <= cols
        indexes = {row["name"] for row in conn.execute("PRAGMA index_list('jobs');").fetchall()}
        assert "idx_jobs_dismiss_source" in indexes

        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "UPDATE jobs SET status = 'INVALID' WHERE slug = 'legacy-dismissed-job'"
            )
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "UPDATE jobs SET dismiss_source = 'bogus' WHERE slug = 'legacy-dismissed-job'"
            )
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "UPDATE jobs SET dismiss_reason_code = 'bogus' WHERE slug = 'legacy-dismissed-job'"
            )

        # Tolerância a rollback com coluna futura desconhecida
        conn.execute("ALTER TABLE jobs ADD COLUMN future_audit_col TEXT DEFAULT 'v99'")

    legacy = repo.get_job("legacy-dismissed-job")
    assert legacy is not None
    assert legacy.dismissed is True
    assert legacy.last_error is not None
    assert "0.50 < 0.60" in legacy.last_error
    assert legacy.dismiss_source is None
    assert legacy.dismiss_reason_code is None
    assert legacy.cutoff_details_json is None
    assert legacy.job_spec_json is None
    assert legacy.llm_provider == "gemini"
    assert legacy.salary_currency == "USD"


def test_real_jobs_db_snapshot_migration_if_present(tmp_path: Path) -> None:
    real_db = Path(__file__).resolve().parents[1] / "data" / "jobs.db"
    if not real_db.is_file():
        pytest.skip("data/jobs.db ausente no ambiente")

    snapshot = tmp_path / "real_jobs_snapshot.db"
    shutil.copy2(real_db, snapshot)

    with sqlite3.connect(snapshot) as conn:
        pre_total = int(conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0])
        pre_dismissed = int(
            conn.execute("SELECT COUNT(*) FROM jobs WHERE dismissed = 1").fetchone()[0]
        )

    repo = JobRepository(snapshot, clock=StepClock())
    repo.migrate()

    with repo.transaction() as conn:
        assert conn.execute("PRAGMA integrity_check;").fetchone()[0] == "ok"
        post_total = int(conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0])
        post_dismissed = int(
            conn.execute("SELECT COUNT(*) FROM jobs WHERE dismissed = 1").fetchone()[0]
        )
        assert post_total == pre_total
        assert post_dismissed == pre_dismissed

    dismissed_jobs = [j for j in repo.list_jobs() if j.dismissed]
    assert len(dismissed_jobs) == pre_dismissed
    for dj in dismissed_jobs:
        assert dj.dismiss_source is None
        assert dj.cutoff_details_json is None


def test_build_exhausted_marks_source_and_reason_without_setting_dismissed(
    repo: JobRepository,
) -> None:
    repo.upsert_new_job("exhausted-job", "Acme", "Backend", "https://acme.test/ex")
    spec = JobSpec(must_haves=["Python"], detected_language="pt")
    graph = EvidenceGraph(
        items=[
            EvidenceItem(
                id="code:repo:python",
                term="Python",
                source_type="code_authored",
                pointer="commit:abc|file:app.py",
                repo="repo",
                verified_import=True,
            )
        ]
    )
    details = spec.evaluate_cutoff(graph, min_must_have_score=0.60).to_cutoff_details()

    f1 = repo.record_build_failure(
        "exhausted-job", "falha 1", cutoff_details=details, job_spec=spec
    )
    assert f1.attempts == 1
    assert f1.dismiss_source is None
    assert f1.dismiss_reason_code is None
    assert f1.dismissed is False

    f2 = repo.record_build_failure("exhausted-job", "falha 2")
    assert f2.attempts == 2
    assert f2.dismiss_source is None
    assert f2.dismiss_reason_code is None

    f3 = repo.record_build_failure("exhausted-job", "falha 3")
    assert f3.attempts == 3
    assert f3.status == JobStatus.NEW
    assert f3.dismissed is False
    assert f3.dismiss_source == DismissSource.BUILD_EXHAUSTED.value
    assert f3.dismiss_reason_code == DismissReasonCode.BUILD_FAILED.value
    assert f3.parse_cutoff_details() == details
    assert f3.parse_job_spec() == spec


def test_cutoff_decision_precedence_and_details_roundtrip() -> None:
    graph = EvidenceGraph(
        items=[
            EvidenceItem(
                id="code:repo:python",
                term="Python",
                source_type="code_authored",
                pointer="commit:abc|file:app.py",
                repo="repo",
                verified_import=True,
            )
        ]
    )

    # 1. hard_blocker vence hard_exclusion e low_coverage
    spec_all = JobSpec(
        hard_blockers=["Visto obrigatório"],
        must_haves=["Python", "Go", "Rust"],
        detected_language="pt",
    )
    dec_all = spec_all.evaluate_cutoff(
        graph,
        min_must_have_score=0.60,
        hard_exclusions=["salesforce"],
        job_text="Usamos Salesforce em produção.",
    )
    assert dec_all.approved is False
    assert dec_all.reason_code == DismissReasonCode.HARD_BLOCKER
    assert dec_all.triggered_hard_blockers == ["Visto obrigatório"]
    assert dec_all.triggered_hard_exclusions == ["salesforce"]
    assert dec_all.min_must_have_score == pytest.approx(0.60)
    details = dec_all.to_cutoff_details()
    assert details.reason_code == DismissReasonCode.HARD_BLOCKER
    assert details.matched_must_haves == ["Python"]
    assert details.missing_must_haves == ["Go", "Rust"]

    # 2. hard_exclusion vence low_coverage
    spec_exc = JobSpec(must_haves=["Python", "Go"], detected_language="pt")
    dec_exc = spec_exc.evaluate_cutoff(
        graph,
        min_must_have_score=0.60,
        hard_exclusions=["snowflake"],
        job_text="Data warehouse em Snowflake.",
    )
    assert dec_exc.approved is False
    assert dec_exc.reason_code == DismissReasonCode.HARD_EXCLUSION
    assert dec_exc.triggered_hard_exclusions == ["snowflake"]

    # 3. Apenas low_coverage
    dec_low = spec_exc.evaluate_cutoff(graph, min_must_have_score=0.60)
    assert dec_low.approved is False
    assert dec_low.reason_code == DismissReasonCode.LOW_COVERAGE

    # 4. Aprovada
    spec_ok = JobSpec(must_haves=["Python"], detected_language="pt")
    dec_ok = spec_ok.evaluate_cutoff(graph, min_must_have_score=0.60)
    assert dec_ok.approved is True
    assert dec_ok.reason_code is None
