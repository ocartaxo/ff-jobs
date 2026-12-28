"""Testes de contratos, migração SQLite e fila de enriquecimento de vagas externas."""

from __future__ import annotations

import sqlite3
import threading
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from pydantic import ValidationError

from ff_jobs.db import JobRepository, JobStatus
from ff_jobs.enrichment import EnrichmentQueue, SQLiteEnrichmentQueue
from ff_jobs.schemas import (
    ApplicationStage,
    ExternalContactInput,
    ExternalJobRemote,
    ExternalJobUpsertPayload,
    external_slug_from_id,
    validate_uuid4,
)

LEGACY_010_DDL = """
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
"""


class AdjustableClock:
    """Relógio controlável para testar backoff exponencial e expiração de lease."""

    def __init__(self, start: datetime | None = None) -> None:
        self.now = start or datetime(2026, 12, 28, 8, 0, 0, tzinfo=UTC)

    def advance(self, **kwargs: int) -> None:
        self.now += timedelta(**kwargs)

    def __call__(self) -> datetime:
        return self.now


def test_external_upsert_payload_rejects_forbidden_keys_and_preserves_nulls() -> None:
    for forbidden_key in ("versao_do_cv", "local", "modelo", "descricao", "skills"):
        with pytest.raises(ValidationError):
            ExternalJobUpsertPayload.model_validate({forbidden_key: "valor"})

    with pytest.raises(ValidationError, match="nota_no_historico"):
        ExternalJobUpsertPayload.model_validate(
            {"nota": "legacy", "nota_no_historico": "nova"}
        )

    with pytest.raises(ValidationError, match="NUL"):
        ExternalJobUpsertPayload(empresa="Acme\x00Corp")

    with pytest.raises(ValidationError, match="YYYY-MM-DD"):
        ExternalJobUpsertPayload(prazo="28/12/2026")

    with pytest.raises(ValidationError, match="encerrada"):
        ExternalJobUpsertPayload(etapa="processo", desfecho="rejeitada")

    contacts_11 = [ExternalContactInput(nome=f"Contato {i}") for i in range(11)]
    with pytest.raises(ValidationError, match="10"):
        ExternalJobUpsertPayload(contatos=contacts_11)

    with pytest.raises(ValidationError, match="principal"):
        ExternalJobUpsertPayload(
            contatos=[
                ExternalContactInput(nome="Ana", principal=True),
                ExternalContactInput(nome="Beto", principal=True),
            ]
        )

    payload = ExternalJobUpsertPayload(
        etapa="processo",
        nota_no_historico="Entrevista técnica marcada",
        link=None,
        prazo=None,
    )
    dumped = payload.model_dump(exclude_unset=True)
    assert dumped == {
        "etapa": "processo",
        "nota_no_historico": "Entrevista técnica marcada",
        "link": None,
        "prazo": None,
    }


def test_validate_uuid4_and_external_slug() -> None:
    valid_id = str(uuid.uuid4())
    assert validate_uuid4(valid_id.upper()) == valid_id.lower()
    assert external_slug_from_id(valid_id) == f"ext-{valid_id.lower()}"

    uuid_v1 = str(uuid.uuid1())
    with pytest.raises(ValueError, match="versão 4"):
        validate_uuid4(uuid_v1)

    with pytest.raises(ValueError, match="UUID v4"):
        validate_uuid4("not-a-uuid")


def test_idempotent_migration_from_010_snapshot_and_sql_constraints(tmp_path: Path) -> None:
    db_file = tmp_path / "legacy_010.db"
    conn = sqlite3.connect(db_file)
    try:
        conn.executescript(LEGACY_010_DDL)
        conn.execute(
            """
            INSERT INTO jobs (slug, company, title, status, created_at, updated_at)
            VALUES (
                'cat-job-1', 'CatCo', 'Backend Engineer', 'NEW',
                '2026-12-01T00:00:00Z', '2026-12-01T00:00:00Z'
            )
            """
        )
        conn.execute(
            """
            INSERT INTO jobs (slug, company, title, status, created_at, updated_at)
            VALUES (
                'cat-job-2', 'AppliedCo', 'Staff Engineer', 'APPLIED',
                '2026-12-01T00:00:00Z', '2026-12-01T00:00:00Z'
            )
            """
        )
        conn.commit()
    finally:
        conn.close()

    repo = JobRepository(db_file)
    repo.migrate()  # 2ª execução idempotente

    with sqlite3.connect(db_file) as check_conn:
        assert check_conn.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
        assert check_conn.execute("PRAGMA foreign_key_check").fetchall() == []
        total = check_conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0]
        assert total == 2
        cat_source = check_conn.execute(
            "SELECT source FROM jobs WHERE slug = 'cat-job-1'"
        ).fetchone()[0]
        assert cat_source == "catalog"

    # CHECK constraints: jobs.status permanece intacto; collection_method e url validam
    with pytest.raises(sqlite3.IntegrityError):
        with repo.transaction() as c:
            c.execute(
                """
                INSERT INTO jobs (slug, status, created_at, updated_at)
                VALUES ('x', 'PAUSED', '2026-01-01', '2026-01-01')
                """
            )

    with pytest.raises(sqlite3.IntegrityError):
        with repo.transaction() as c:
            c.execute(
                """
                INSERT INTO external_enrichment_queue (job_slug, url, state, updated_at)
                VALUES ('cat-job-1', '   ', 'PENDING', '2026-12-28T00:00:00Z')
                """
            )

    with pytest.raises(sqlite3.IntegrityError):
        with repo.transaction() as c:
            c.execute(
                """
                INSERT INTO external_enrichment_queue (
                    job_slug, url, state, collection_method, updated_at
                ) VALUES ('cat-job-1', NULL, 'DONE', 'selenium_scraper', '2026-12-28T00:00:00Z')
                """
            )

    # url NULL é aceita (vagas sem link enriquecidas manualmente)
    with repo.transaction() as c:
        c.execute(
            """
            INSERT INTO external_enrichment_queue (
                job_slug, url, state, collection_method, updated_at
            ) VALUES ('cat-job-1', NULL, 'DONE', 'manual', '2026-12-28T00:00:00Z')
            """
        )


def test_queue_idempotency_crash_safety_backoff_and_link_change(tmp_path: Path) -> None:
    clock = AdjustableClock()
    repo = JobRepository(tmp_path / "jobs.db", clock=clock)
    queue: EnrichmentQueue = SQLiteEnrichmentQueue(repo, clock=clock)
    assert isinstance(queue, EnrichmentQueue)

    ext_id = str(uuid.uuid4())
    remote = ExternalJobRemote.from_api_dict(
        {
            "id": ext_id,
            "empresa": "Acme",
            "cargo": "Senior Backend Engineer",
            "link": "https://boards.greenhouse.io/acme/jobs/123",
            "etapa": "guardada",
        }
    )
    sync_res = repo.upsert_external_skeleton(remote)
    assert sync_res.created is True
    assert sync_res.enqueued is True
    slug = sync_res.slug

    # list_pending_for_build ignora registro-esqueleto (CA-09)
    assert repo.list_pending_for_build(limit=10) == []

    # claim_pending não altera state (crash-safety) e aplica lease
    claimed = queue.claim_pending(limit=5)
    assert len(claimed) == 1
    assert claimed[0].state == "PENDING"
    assert claimed[0].lease_owner is not None
    assert queue.claim_pending(limit=5) == []  # protegido por lease ativo

    # Simula SIGKILL: após expirar lease, item continua PENDING e volta a ser elegível
    clock.advance(seconds=181)
    reclaimed = queue.claim_pending(limit=5)
    assert len(reclaimed) == 1

    # Backoff exponencial: 5 min -> 30 min -> FAILED em 3 tentativas
    r1 = queue.mark_retry(slug, "503 Service Unavailable")
    assert r1.state == "PENDING"
    assert r1.attempts == 1
    assert r1.next_retry_at == (clock.now + timedelta(minutes=5)).isoformat()
    assert queue.claim_pending(limit=5) == []  # ainda antes de next_retry_at

    clock.advance(minutes=5)
    assert len(queue.claim_pending(limit=5)) == 1
    # Retry-After > backoff (30 min = 1800s vs 2400s) prevalece
    r2 = queue.mark_retry(slug, "429 Too Many Requests", retry_after_seconds=2400.0)
    assert r2.state == "PENDING"
    assert r2.attempts == 2
    assert r2.next_retry_at == (clock.now + timedelta(seconds=2400)).isoformat()

    clock.advance(seconds=2400)
    assert len(queue.claim_pending(limit=5)) == 1
    r3 = queue.mark_retry(slug, "502 Bad Gateway")
    assert r3.state == "FAILED"
    assert r3.attempts == 3
    assert r3.next_retry_at is None

    # Troca de link em item FAILED reenfileira automaticamente para PENDING
    remote_new_link = ExternalJobRemote.from_api_dict(
        {
            "id": ext_id,
            "empresa": "Acme",
            "cargo": "Senior Backend Engineer",
            "link": "https://jobs.lever.co/acme/new-posting",
            "etapa": "guardada",
        }
    )
    res2 = repo.upsert_external_skeleton(remote_new_link)
    assert res2.requeued_link_changed is True
    item_after = queue.get_item(slug)
    assert item_after is not None
    assert item_after.state == "PENDING"
    assert item_after.attempts == 0

    # Marca DONE e valida idempotência de enqueue com mesma URL
    enriched_job = queue.mark_done(
        slug,
        "lever_api",
        {
            "slug": slug,
            "source": "rebase_external",
            "external_id": ext_id,
            "title": "Senior Backend Engineer",
            "company": {"name": "Acme"},
            "description_md": "Backend role with Go, Kubernetes and PostgreSQL experience." * 3,
            "skills": ["go", "kubernetes", "postgres"],
        },
        hiring_models=["pj"],
    )
    assert enriched_job.enriched_at is not None
    assert len(repo.list_pending_for_build(limit=10)) == 1

    same_enqueue = queue.enqueue(slug, "https://jobs.lever.co/acme/new-posting")
    assert same_enqueue.state == "DONE"  # idempotente, não rebaixa


def test_concurrent_claim_pending_prevents_double_processing(tmp_path: Path) -> None:
    db_file = tmp_path / "concurrent.db"
    clock = AdjustableClock()
    repo = JobRepository(db_file, clock=clock)
    for i in range(4):
        uid = str(uuid.uuid4())
        repo.upsert_external_skeleton(
            ExternalJobRemote.from_api_dict(
                {
                    "id": uid,
                    "empresa": f"Corp {i}",
                    "cargo": "Backend Engineer",
                    "link": f"https://jobs.lever.co/corp{i}/{uid}",
                    "etapa": "guardada",
                }
            )
        )

    barrier = threading.Barrier(2)
    claimed_per_worker: list[list[str]] = [[], []]
    errors: list[BaseException] = []

    def worker(idx: int) -> None:
        try:
            worker_repo = JobRepository(db_file, clock=clock, auto_migrate=False)
            worker_queue = SQLiteEnrichmentQueue(worker_repo, clock=clock)
            barrier.wait(timeout=5.0)
            items = worker_queue.claim_pending(limit=2)
            claimed_per_worker[idx] = [it.job_slug for it in items]
        except BaseException as exc:  # pragma: no cover - só se falhar
            errors.append(exc)

    t1 = threading.Thread(target=worker, args=(0,))
    t2 = threading.Thread(target=worker, args=(1,))
    t1.start()
    t2.start()
    t1.join(timeout=10.0)
    t2.join(timeout=10.0)

    assert not errors
    all_claimed = claimed_per_worker[0] + claimed_per_worker[1]
    assert len(all_claimed) == 4
    assert len(set(all_claimed)) == 4


def test_manual_done_without_prior_queue_row_and_remote_closed_applied_preservation(
    tmp_path: Path,
) -> None:
    clock = AdjustableClock()
    repo = JobRepository(tmp_path / "manual.db", clock=clock)
    queue = SQLiteEnrichmentQueue(repo, clock=clock)

    # 1. Vaga sem link (--allow-no-link) enriquecida manualmente sem linha prévia na fila
    no_link_id = str(uuid.uuid4())
    res_no_link = repo.upsert_external_skeleton(
        ExternalJobRemote.from_api_dict(
            {
                "id": no_link_id,
                "empresa": "IndicacaoCo",
                "cargo": "Staff Engineer",
                "link": None,
                "etapa": "guardada",
            }
        )
    )
    assert res_no_link.enqueued is False
    assert queue.get_item(res_no_link.slug) is None

    updated = queue.upsert_manual_done(
        res_no_link.slug,
        None,
        {
            "slug": res_no_link.slug,
            "source": "rebase_external",
            "external_id": no_link_id,
            "description_md": "Vaga recebida por indicação direta.",
        },
        hiring_models=["pj"],
    )
    assert updated.enriched_at is not None
    q_item = queue.get_item(res_no_link.slug)
    assert q_item is not None
    assert q_item.state == "DONE"
    assert q_item.url is None
    assert q_item.collection_method == "manual"

    # 2. Vaga encerrada com histórico contendo 'aplicada' preserva status=APPLIED (CA-08)
    closed_applied_id = str(uuid.uuid4())
    repo.upsert_external_skeleton(
        ExternalJobRemote.from_api_dict(
            {
                "id": closed_applied_id,
                "empresa": "AppliedCo",
                "cargo": "Backend Go",
                "link": "https://jobs.lever.co/appliedco/123",
                "etapa": "encerrada",
                "desfecho": "rejeitada",
                "historico": [
                    {"etapa": "guardada"},
                    {"etapa": "aplicada"},
                    {"etapa": "encerrada"},
                ],
            }
        )
    )
    job_applied = repo.get_job(external_slug_from_id(closed_applied_id))
    assert job_applied is not None
    assert job_applied.status == JobStatus.APPLIED
    assert job_applied.dismissed is False
    assert job_applied.dismiss_reason_code is None
    assert job_applied.stage == ApplicationStage.REJECTED

    # 3. Vaga encerrada sem histórico de candidatura é marcada remote_closed se NEW
    closed_unapplied_id = str(uuid.uuid4())
    repo.upsert_external_skeleton(
        ExternalJobRemote.from_api_dict(
            {
                "id": closed_unapplied_id,
                "empresa": "NeverAppliedCo",
                "cargo": "Backend Python",
                "link": "https://jobs.lever.co/never/456",
                "etapa": "encerrada",
                "historico": [{"etapa": "guardada"}],
            }
        )
    )
    job_closed = repo.get_job(external_slug_from_id(closed_unapplied_id))
    assert job_closed is not None
    assert job_closed.status == JobStatus.NEW
    assert job_closed.dismissed is True
    assert job_closed.dismiss_source == "remote"
    assert job_closed.dismiss_reason_code == "remote_closed"
