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


@dataclass(frozen=True, slots=True)
class ReadyQueueItem(JobRecord):
    """Item da fila `READY_TO_APPLY` enriquecido com sinalização de duplicidade de `apply_url`."""

    duplicate_apply_url: bool = False
    duplicate_slugs: tuple[str, ...] = ()


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS jobs (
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

CREATE INDEX IF NOT EXISTS idx_jobs_status_dismissed
    ON jobs (status, dismissed);

CREATE INDEX IF NOT EXISTS idx_jobs_apply_url
    ON jobs (apply_url);
"""


def _row_to_job_record(row: sqlite3.Row) -> JobRecord:
    raw_models = json.loads(row["hiring_models"]) if row["hiring_models"] else []
    raw_payload = json.loads(row["raw_payload"]) if row["raw_payload"] else {}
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

    def _open_connection(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self._db_target, uri=self._use_uri, timeout=10.0)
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

    def migrate(self) -> None:
        """Executa migração idempotente criando a tabela `jobs` e seus índices."""
        with self.transaction() as conn:
            conn.executescript(SCHEMA_SQL)

    def get_job(self, slug: str) -> JobRecord | None:
        """Busca uma vaga pelo `slug`, ou retorna `None` se inexistente."""
        with self.transaction() as conn:
            row = conn.execute("SELECT * FROM jobs WHERE slug = ?", (slug,)).fetchone()
        return _row_to_job_record(row) if row is not None else None

    def _require_job_in_tx(self, conn: sqlite3.Connection, slug: str) -> JobRecord:
        row = conn.execute("SELECT * FROM jobs WHERE slug = ?", (slug,)).fetchone()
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
        """Lista vagas elegíveis para build (`NEW`, `dismissed = 0`, `attempts < max_attempts`)."""
        if limit < 0:
            raise ValueError("O parâmetro 'limit' deve ser >= 0.")
        if max_attempts < 1:
            raise ValueError("O parâmetro 'max_attempts' deve ser >= 1.")
        if limit == 0:
            return []

        with self.transaction() as conn:
            rows = conn.execute(
                """
                SELECT *
                FROM jobs
                WHERE status = 'NEW'
                  AND dismissed = 0
                  AND attempts < ?
                ORDER BY COALESCE(published_at, '') DESC, created_at ASC, slug ASC
                LIMIT ?
                """,
                (max_attempts, limit),
            ).fetchall()
        return [_row_to_job_record(row) for row in rows]

    def mark_ready_to_apply(
        self,
        slug: str,
        match_score: float,
        tex_path: str | Path,
        pdf_path: str | Path,
        sha256: str,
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
                    cv_generated_at = ?,
                    updated_at = ?
                WHERE slug = ? AND status = 'NEW'
                """,
                (
                    float(match_score),
                    str(tex_path),
                    str(pdf_path),
                    sha256,
                    now,
                    now,
                    slug,
                ),
            )
            return self._require_job_in_tx(conn, slug)

    def record_build_failure(self, slug: str, error_msg: str) -> JobRecord:
        """Incrementa `attempts`, registra `last_error` e mantém a vaga em `NEW`."""
        now = self._now_iso()
        with self.transaction() as conn:
            current = self._require_job_in_tx(conn, slug)
            if current.status != JobStatus.NEW:
                raise InvalidStateTransitionError(
                    f"Não é permitido registrar falha de build para {slug!r} em estado "
                    f"{current.status.value} (apenas vagas NEW podem registrar falha)."
                )
            conn.execute(
                """
                UPDATE jobs
                SET attempts = attempts + 1,
                    last_error = ?,
                    status = 'NEW',
                    updated_at = ?
                WHERE slug = ? AND status = 'NEW'
                """,
                (error_msg, now, slug),
            )
            return self._require_job_in_tx(conn, slug)

    def mark_dismissed(self, slug: str, reason: str | None = None) -> JobRecord:
        """Marca `dismissed = 1` preservando o `status` atual."""
        now = self._now_iso()
        with self.transaction() as conn:
            self._require_job_in_tx(conn, slug)
            conn.execute(
                """
                UPDATE jobs
                SET dismissed = 1,
                    last_error = COALESCE(?, last_error),
                    updated_at = ?
                WHERE slug = ?
                """,
                (reason, now, slug),
            )
            return self._require_job_in_tx(conn, slug)

    def list_ready_queue(self) -> list[ReadyQueueItem]:
        """Lista vagas em `READY_TO_APPLY` não descartadas, sinalizando `apply_url` duplicada."""
        with self.transaction() as conn:
            rows = conn.execute(
                """
                SELECT *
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
                    duplicate_apply_url=bool(peers),
                    duplicate_slugs=peers,
                )
            )
        return queue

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
