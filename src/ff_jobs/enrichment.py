"""Protocolos injetáveis e fila SQLite de enriquecimento de vagas externas."""

from __future__ import annotations

import sqlite3
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any, Final, Protocol, runtime_checkable
from uuid import uuid4

from ff_jobs.db import JobRecord, JobRepository
from ff_jobs.schemas import (
    CollectedExternalJob,
    CollectionMethod,
    EnrichmentQueueItem,
    EnrichmentState,
    SalaryInfo,
    strip_nul_bytes,
)

RETRY_BACKOFF_MINUTES: Final[tuple[int, ...]] = (5, 30, 120)
DEFAULT_MAX_ENRICH_ATTEMPTS: Final[int] = 3
DEFAULT_LEASE_SECONDS: Final[int] = 180


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _row_to_queue_item(row: sqlite3.Row) -> EnrichmentQueueItem:
    return EnrichmentQueueItem(
        job_slug=str(row["job_slug"]),
        url=str(row["url"]) if row["url"] is not None else None,
        state=str(row["state"]),  # type: ignore[arg-type]
        attempts=int(row["attempts"]),
        next_retry_at=str(row["next_retry_at"]) if row["next_retry_at"] is not None else None,
        collection_method=(
            str(row["collection_method"]) if row["collection_method"] is not None else None  # type: ignore[arg-type]
        ),
        last_error=str(row["last_error"]) if row["last_error"] is not None else None,
        updated_at=str(row["updated_at"]),
        completed_at=str(row["completed_at"]) if row["completed_at"] is not None else None,
        lease_owner=str(row["lease_owner"]) if row["lease_owner"] is not None else None,
        lease_expires_at=(
            str(row["lease_expires_at"]) if row["lease_expires_at"] is not None else None
        ),
    )


@runtime_checkable
class ExternalJobCollector(Protocol):
    """Protocolo injetável para coleta HTTP/HTML segura de uma URL externa."""

    def collect(self, url: str, *, timeout: float = 15.0) -> CollectedExternalJob: ...


@runtime_checkable
class EnrichmentQueue(Protocol):
    """Protocolo injetável da fila persistente de enriquecimento de vagas externas."""

    def enqueue(self, job_slug: str, url: str | None) -> EnrichmentQueueItem: ...

    def claim_pending(
        self,
        limit: int,
        *,
        slug: str | None = None,
        include_failed: bool = False,
        lease_seconds: int = DEFAULT_LEASE_SECONDS,
    ) -> list[EnrichmentQueueItem]: ...

    def mark_done(
        self,
        job_slug: str,
        method: CollectionMethod,
        enriched_payload: Mapping[str, Any],
        *,
        salary_info: SalaryInfo | None = None,
        hiring_models: Sequence[str] | None = None,
        apply_url: str | None = None,
        published_at: str | None = None,
        salary_raw: str | None = None,
        title: str | None = None,
        company: str | None = None,
    ) -> JobRecord: ...

    def mark_retry(
        self,
        job_slug: str,
        error: str,
        next_retry_at: str | None = None,
        *,
        retry_after_seconds: float | None = None,
        max_attempts: int = DEFAULT_MAX_ENRICH_ATTEMPTS,
    ) -> EnrichmentQueueItem: ...

    def mark_needs_manual(self, job_slug: str, reason: str) -> EnrichmentQueueItem: ...

    def mark_failed(self, job_slug: str, reason: str) -> EnrichmentQueueItem: ...

    def reset_for_retry(self, job_slug: str) -> EnrichmentQueueItem: ...

    def reset_for_re_enrich(
        self,
        *,
        slug: str | None = None,
        all_done: bool = False,
    ) -> int: ...

    def upsert_manual_done(
        self,
        job_slug: str,
        url: str | None,
        enriched_payload: Mapping[str, Any],
        *,
        salary_info: SalaryInfo | None = None,
        hiring_models: Sequence[str] | None = None,
        apply_url: str | None = None,
        published_at: str | None = None,
        salary_raw: str | None = None,
        title: str | None = None,
        company: str | None = None,
    ) -> JobRecord: ...

    def get_item(self, job_slug: str) -> EnrichmentQueueItem | None: ...

    def count_by_state(self) -> dict[EnrichmentState, int]: ...


class SQLiteEnrichmentQueue:
    """Implementação SQLite WAL da fila `external_enrichment_queue` com lease."""

    def __init__(
        self,
        repository: JobRepository,
        *,
        clock: Callable[[], datetime] = _utc_now,
    ) -> None:
        self._repo = repository
        self._clock = clock

    def _now(self) -> datetime:
        return self._clock().astimezone(UTC)

    def _now_iso(self) -> str:
        return self._now().isoformat()

    def get_item(self, job_slug: str) -> EnrichmentQueueItem | None:
        """Retorna o item da fila para `job_slug`, ou `None` se não existir."""
        with self._repo.transaction() as conn:
            row = conn.execute(
                "SELECT * FROM external_enrichment_queue WHERE job_slug = ?",
                (job_slug,),
            ).fetchone()
        return _row_to_queue_item(row) if row is not None else None

    def list_items(self) -> list[EnrichmentQueueItem]:
        """Lista todos os itens da fila em ordem determinística."""
        with self._repo.transaction() as conn:
            rows = conn.execute(
                "SELECT * FROM external_enrichment_queue ORDER BY updated_at ASC, job_slug ASC"
            ).fetchall()
        return [_row_to_queue_item(row) for row in rows]

    def count_by_state(self) -> dict[EnrichmentState, int]:
        """Retorna contagem de itens por estado na fila."""
        counts: dict[EnrichmentState, int] = {
            "PENDING": 0,
            "DONE": 0,
            "NEEDS_MANUAL": 0,
            "FAILED": 0,
        }
        with self._repo.transaction() as conn:
            rows = conn.execute(
                "SELECT state, COUNT(*) AS qty FROM external_enrichment_queue GROUP BY state"
            ).fetchall()
        for row in rows:
            state_str = str(row["state"])
            if state_str in counts:
                counts[state_str] = int(row["qty"])  # type: ignore[index]
        return counts

    def enqueue(self, job_slug: str, url: str | None) -> EnrichmentQueueItem:
        """Enfileira ou atualiza URL com idempotência (não rebaixa `DONE` com mesma URL)."""
        clean_slug = job_slug.strip()
        if not clean_slug:
            raise ValueError("O campo 'job_slug' não pode ser vazio.")
        clean_url = strip_nul_bytes(url).strip() if url is not None and url.strip() else None
        now_iso = self._now_iso()

        with self._repo.immediate_transaction() as conn:
            existing = conn.execute(
                "SELECT * FROM external_enrichment_queue WHERE job_slug = ?",
                (clean_slug,),
            ).fetchone()

            if existing is None:
                conn.execute(
                    """
                    INSERT INTO external_enrichment_queue (
                        job_slug, url, state, attempts, next_retry_at,
                        collection_method, last_error, updated_at, completed_at,
                        lease_owner, lease_expires_at
                    ) VALUES (?, ?, 'PENDING', 0, NULL, NULL, NULL, ?, NULL, NULL, NULL)
                    """,
                    (clean_slug, clean_url, now_iso),
                )
            else:
                old_url = str(existing["url"]) if existing["url"] is not None else None
                old_state = str(existing["state"])
                if clean_url is not None and old_url != clean_url:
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
                        (clean_url, now_iso, clean_slug),
                    )
                elif clean_url is None and old_url is not None:
                    new_state = "NEEDS_MANUAL" if old_state == "PENDING" else old_state
                    conn.execute(
                        """
                        UPDATE external_enrichment_queue
                        SET url = NULL,
                            state = ?,
                            lease_owner = NULL,
                            lease_expires_at = NULL,
                            updated_at = ?
                        WHERE job_slug = ?
                        """,
                        (new_state, now_iso, clean_slug),
                    )

            row = conn.execute(
                "SELECT * FROM external_enrichment_queue WHERE job_slug = ?",
                (clean_slug,),
            ).fetchone()
            assert row is not None
            return _row_to_queue_item(row)

    def claim_pending(
        self,
        limit: int,
        *,
        slug: str | None = None,
        include_failed: bool = False,
        lease_seconds: int = DEFAULT_LEASE_SECONDS,
    ) -> list[EnrichmentQueueItem]:
        """Reivindica itens `PENDING` elegíveis dentro de `BEGIN IMMEDIATE` com lease temporário.

        Não altera `state` antes da conclusão da coleta (crash-safety em SIGKILL), mas grava
        `lease_owner` e `lease_expires_at` para evitar processamento duplicado concorrente.
        """
        if limit < 0:
            raise ValueError("O parâmetro 'limit' deve ser >= 0.")
        if limit == 0:
            return []
        if lease_seconds < 1:
            raise ValueError("O parâmetro 'lease_seconds' deve ser >= 1.")

        now = self._now()
        now_iso = now.isoformat()
        lease_expires_iso = (now + timedelta(seconds=lease_seconds)).isoformat()
        lease_owner = uuid4().hex
        clean_slug = slug.strip() if slug is not None and slug.strip() else None

        with self._repo.immediate_transaction() as conn:
            if include_failed:
                if clean_slug is not None:
                    conn.execute(
                        """
                        UPDATE external_enrichment_queue
                        SET state = 'PENDING',
                            attempts = 0,
                            next_retry_at = NULL,
                            last_error = NULL,
                            lease_owner = NULL,
                            lease_expires_at = NULL,
                            updated_at = ?
                        WHERE state = 'FAILED'
                          AND url IS NOT NULL
                          AND job_slug = ?
                        """,
                        (now_iso, clean_slug),
                    )
                else:
                    conn.execute(
                        """
                        UPDATE external_enrichment_queue
                        SET state = 'PENDING',
                            attempts = 0,
                            next_retry_at = NULL,
                            last_error = NULL,
                            lease_owner = NULL,
                            lease_expires_at = NULL,
                            updated_at = ?
                        WHERE state = 'FAILED'
                          AND url IS NOT NULL
                        """,
                        (now_iso,),
                    )

            slug_clause = "AND job_slug = ?" if clean_slug is not None else ""
            params: list[Any] = [now_iso, now_iso]
            if clean_slug is not None:
                params.append(clean_slug)
            params.append(limit)

            rows = conn.execute(
                f"""
                SELECT *
                FROM external_enrichment_queue
                WHERE state = 'PENDING'
                  AND (next_retry_at IS NULL OR next_retry_at <= ?)
                  AND (lease_expires_at IS NULL OR lease_expires_at <= ?)
                  {slug_clause}
                ORDER BY updated_at ASC, job_slug ASC
                LIMIT ?
                """,
                tuple(params),
            ).fetchall()

            if not rows:
                return []

            claimed_slugs = [str(r["job_slug"]) for r in rows]
            placeholders = ", ".join("?" for _ in claimed_slugs)
            conn.execute(
                f"""
                UPDATE external_enrichment_queue
                SET lease_owner = ?,
                    lease_expires_at = ?
                WHERE job_slug IN ({placeholders})
                """,
                (lease_owner, lease_expires_iso, *claimed_slugs),
            )
            refreshed_rows = conn.execute(
                f"""
                SELECT *
                FROM external_enrichment_queue
                WHERE job_slug IN ({placeholders})
                ORDER BY updated_at ASC, job_slug ASC
                """,
                tuple(claimed_slugs),
            ).fetchall()

        return [_row_to_queue_item(r) for r in refreshed_rows]

    def mark_done(
        self,
        job_slug: str,
        method: CollectionMethod,
        enriched_payload: Mapping[str, Any],
        *,
        salary_info: SalaryInfo | None = None,
        hiring_models: Sequence[str] | None = None,
        apply_url: str | None = None,
        published_at: str | None = None,
        salary_raw: str | None = None,
        title: str | None = None,
        company: str | None = None,
    ) -> JobRecord:
        """Persiste dados enriquecidos em `jobs` e finaliza a fila em `DONE` atomicamente."""
        return self._repo.apply_external_enrichment(
            job_slug,
            enriched_payload=enriched_payload,
            collection_method=method,
            salary_info=salary_info,
            hiring_models=hiring_models,
            apply_url=apply_url,
            published_at=published_at,
            salary_raw=salary_raw,
            title=title,
            company=company,
        )

    def mark_retry(
        self,
        job_slug: str,
        error: str,
        next_retry_at: str | None = None,
        *,
        retry_after_seconds: float | None = None,
        max_attempts: int = DEFAULT_MAX_ENRICH_ATTEMPTS,
    ) -> EnrichmentQueueItem:
        """Incrementa `attempts`, aplica backoff exponencial ou promove para `FAILED`."""
        if max_attempts < 1:
            raise ValueError("O parâmetro 'max_attempts' deve ser >= 1.")
        now = self._now()
        now_iso = now.isoformat()
        clean_err = strip_nul_bytes(error).strip()[:1000]

        with self._repo.immediate_transaction() as conn:
            row = conn.execute(
                "SELECT * FROM external_enrichment_queue WHERE job_slug = ?",
                (job_slug,),
            ).fetchone()
            if row is None:
                raise KeyError(f"Item não encontrado na fila de enriquecimento: {job_slug!r}")

            new_attempts = int(row["attempts"]) + 1
            if new_attempts >= max_attempts:
                new_state = "FAILED"
                computed_next_retry: str | None = None
            else:
                new_state = "PENDING"
                if next_retry_at is not None:
                    computed_next_retry = next_retry_at
                else:
                    idx = min(new_attempts - 1, len(RETRY_BACKOFF_MINUTES) - 1)
                    backoff_seconds = float(RETRY_BACKOFF_MINUTES[idx] * 60)
                    if retry_after_seconds is not None and retry_after_seconds > backoff_seconds:
                        backoff_seconds = float(retry_after_seconds)
                    computed_next_retry = (now + timedelta(seconds=backoff_seconds)).isoformat()

            conn.execute(
                """
                UPDATE external_enrichment_queue
                SET state = ?,
                    attempts = ?,
                    next_retry_at = ?,
                    last_error = ?,
                    lease_owner = NULL,
                    lease_expires_at = NULL,
                    updated_at = ?
                WHERE job_slug = ?
                """,
                (new_state, new_attempts, computed_next_retry, clean_err, now_iso, job_slug),
            )
            updated = conn.execute(
                "SELECT * FROM external_enrichment_queue WHERE job_slug = ?",
                (job_slug,),
            ).fetchone()
            assert updated is not None
            return _row_to_queue_item(updated)

    def mark_needs_manual(self, job_slug: str, reason: str) -> EnrichmentQueueItem:
        """Transiciona imediatamente o item para `NEEDS_MANUAL` limpando o lease."""
        now_iso = self._now_iso()
        clean_reason = strip_nul_bytes(reason).strip()[:1000]
        with self._repo.immediate_transaction() as conn:
            cursor = conn.execute(
                """
                UPDATE external_enrichment_queue
                SET state = 'NEEDS_MANUAL',
                    next_retry_at = NULL,
                    last_error = ?,
                    lease_owner = NULL,
                    lease_expires_at = NULL,
                    updated_at = ?
                WHERE job_slug = ?
                """,
                (clean_reason, now_iso, job_slug),
            )
            if cursor.rowcount == 0:
                raise KeyError(f"Item não encontrado na fila de enriquecimento: {job_slug!r}")
            row = conn.execute(
                "SELECT * FROM external_enrichment_queue WHERE job_slug = ?",
                (job_slug,),
            ).fetchone()
            assert row is not None
            return _row_to_queue_item(row)

    def mark_failed(self, job_slug: str, reason: str) -> EnrichmentQueueItem:
        """Transiciona imediatamente o item para `FAILED` limpando o lease."""
        now_iso = self._now_iso()
        clean_reason = strip_nul_bytes(reason).strip()[:1000]
        with self._repo.immediate_transaction() as conn:
            cursor = conn.execute(
                """
                UPDATE external_enrichment_queue
                SET state = 'FAILED',
                    next_retry_at = NULL,
                    last_error = ?,
                    lease_owner = NULL,
                    lease_expires_at = NULL,
                    updated_at = ?
                WHERE job_slug = ?
                """,
                (clean_reason, now_iso, job_slug),
            )
            if cursor.rowcount == 0:
                raise KeyError(f"Item não encontrado na fila de enriquecimento: {job_slug!r}")
            row = conn.execute(
                "SELECT * FROM external_enrichment_queue WHERE job_slug = ?",
                (job_slug,),
            ).fetchone()
            assert row is not None
            return _row_to_queue_item(row)

    def reset_for_retry(self, job_slug: str) -> EnrichmentQueueItem:
        """Reseta manualmente `attempts=0` e `next_retry_at=NULL` voltando para `PENDING`."""
        now_iso = self._now_iso()
        with self._repo.immediate_transaction() as conn:
            cursor = conn.execute(
                """
                UPDATE external_enrichment_queue
                SET state = 'PENDING',
                    attempts = 0,
                    next_retry_at = NULL,
                    last_error = NULL,
                    lease_owner = NULL,
                    lease_expires_at = NULL,
                    updated_at = ?
                WHERE job_slug = ?
                """,
                (now_iso, job_slug),
            )
            if cursor.rowcount == 0:
                raise KeyError(f"Item não encontrado na fila de enriquecimento: {job_slug!r}")
            row = conn.execute(
                "SELECT * FROM external_enrichment_queue WHERE job_slug = ?",
                (job_slug,),
            ).fetchone()
            assert row is not None
            return _row_to_queue_item(row)

    def reset_for_re_enrich(
        self,
        *,
        slug: str | None = None,
        all_done: bool = False,
    ) -> int:
        """Reenfileira itens `DONE` (com `url IS NOT NULL`) para reexecução sob `--re-enrich`."""
        if slug is None and not all_done:
            raise ValueError("Re-enriquecimento exige 'slug' específico ou 'all_done=True'.")
        now_iso = self._now_iso()
        with self._repo.immediate_transaction() as conn:
            if slug is not None:
                cursor = conn.execute(
                    """
                    UPDATE external_enrichment_queue
                    SET state = 'PENDING',
                        attempts = 0,
                        next_retry_at = NULL,
                        last_error = NULL,
                        lease_owner = NULL,
                        lease_expires_at = NULL,
                        updated_at = ?
                    WHERE job_slug = ?
                      AND state = 'DONE'
                      AND url IS NOT NULL
                    """,
                    (now_iso, slug.strip()),
                )
            else:
                cursor = conn.execute(
                    """
                    UPDATE external_enrichment_queue
                    SET state = 'PENDING',
                        attempts = 0,
                        next_retry_at = NULL,
                        last_error = NULL,
                        lease_owner = NULL,
                        lease_expires_at = NULL,
                        updated_at = ?
                    WHERE state = 'DONE'
                      AND url IS NOT NULL
                    """,
                    (now_iso,),
                )
            return int(cursor.rowcount)

    def upsert_manual_done(
        self,
        job_slug: str,
        url: str | None,
        enriched_payload: Mapping[str, Any],
        *,
        salary_info: SalaryInfo | None = None,
        hiring_models: Sequence[str] | None = None,
        apply_url: str | None = None,
        published_at: str | None = None,
        salary_raw: str | None = None,
        title: str | None = None,
        company: str | None = None,
    ) -> JobRecord:
        """Grava descrição manual (`collection_method='manual'`) em qualquer estado ou sem linha."""
        return self._repo.apply_external_enrichment(
            job_slug,
            enriched_payload=enriched_payload,
            collection_method="manual",
            salary_info=salary_info,
            hiring_models=hiring_models,
            apply_url=apply_url,
            published_at=published_at,
            salary_raw=salary_raw,
            title=title,
            company=company,
            url_for_queue=url,
        )
