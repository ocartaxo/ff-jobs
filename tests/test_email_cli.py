"""Testes E2E dos comandos CLI do rastreador de e-mails (`inbox-sync`/`stats`/`events`)."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from email.message import EmailMessage
from pathlib import Path
from typing import Any

from typer.testing import CliRunner

from ff_jobs.cli import create_app
from ff_jobs.config import EmailConfig
from ff_jobs.db import JobRepository, JobStatus
from ff_jobs.email_client import FetchedRawEmail, FolderFetchBatch
from ff_jobs.schemas import (
    ApplicationStage,
    CVData,
    EmailCategory,
    EmailClassification,
    EvidenceGraph,
    JobSpec,
    RawEmailEnvelope,
)


class _FakeEmailProvider:
    def __init__(self, raw_messages: Sequence[bytes]) -> None:
        self._raw = list(raw_messages)
        self.fetch_calls = 0

    def fetch_folder(
        self,
        folder: str,
        *,
        uidvalidity: int | None = None,
        last_uid: int = 0,
        since_days: int = 30,
        limit: int | None = None,
    ) -> FolderFetchBatch:
        self.fetch_calls += 1
        items = [
            FetchedRawEmail(uid=i + 1, folder=folder, raw_bytes=raw)
            for i, raw in enumerate(self._raw)
        ]
        if uidvalidity == 4242 and last_uid > 0:
            items = [i for i in items if (i.uid or 0) > last_uid]
        if limit is not None:
            items = items[:limit]
        base = last_uid if uidvalidity == 4242 else 0
        highest = max([base, *(i.uid or 0 for i in items)])
        return FolderFetchBatch(
            folder=folder,
            uidvalidity=4242,
            highest_uid=highest,
            messages=tuple(items),
        )

    def close(self) -> None:
        pass


class _FakeEmailLLM:
    def __init__(self) -> None:
        self.calls: list[str] = []

    def extract_job_spec(
        self,
        *,
        job_payload: Mapping[str, Any],
        evidence_graph: EvidenceGraph,
    ) -> JobSpec:
        raise NotImplementedError

    def synthesize_cv(
        self,
        *,
        job_payload: Mapping[str, Any],
        job_spec: JobSpec,
        evidence_graph: EvidenceGraph,
        candidate_context: Mapping[str, Any] | None = None,
        gate_errors: Sequence[str] = (),
        previous_cv_data: CVData | None = None,
    ) -> CVData:
        raise NotImplementedError

    def classify_recruitment_email(
        self,
        *,
        envelope: RawEmailEnvelope,
        thread_context: Sequence[Mapping[str, Any]] = (),
        known_companies: Sequence[str] = (),
    ) -> EmailClassification:
        self.calls.append(envelope.message_id)
        if "alucinacao" in envelope.message_id:
            return EmailClassification(
                category=EmailCategory.OFFER,
                classifier_source="llm",
                classifier_version="llm-v1:fake",
                evidence_quote="Quote invented by model that is absent from email",
                confidence=0.95,
                company="UnmatchedCo",
            )
        return EmailClassification(
            category=EmailCategory.INTERVIEW,
            classifier_source="llm",
            classifier_version="llm-v1:fake",
            evidence_quote="gostaria de conversar com voce na quinta-feira",
            confidence=0.91,
            company="Beta",
            role="Staff Engineer",
        )


class _FakeRebaseClient:
    def __init__(self) -> None:
        self.updated_stages: list[dict[str, Any]] = []
        self.external_calls = 0

    def get_external_jobs(self) -> list[dict[str, Any]]:
        self.external_calls += 1
        return [
            {
                "id": "ext-99",
                "empresa": "ExternalCorp",
                "titulo": "Principal Engineer",
                "url": "https://boards.greenhouse.io/externalcorp/99",
            }
        ]

    def update_job_stage(
        self,
        slug: str,
        etapa: str,
        nota: str | None = None,
        *,
        proximo_passo: str | None = None,
        prazo: str | None = None,
        vez: str | None = None,
    ) -> dict[str, Any]:
        entry = {
            "slug": slug,
            "etapa": etapa,
            "nota": nota,
            "proximo_passo": proximo_passo,
            "prazo": prazo,
        }
        self.updated_stages.append(entry)
        return {"ok": True}


def _make_eml(
    *,
    message_id: str,
    sender: str,
    subject: str,
    body: str,
    date: str,
    dkim_domain: str | None = None,
    in_reply_to: str | None = None,
    references: str | None = None,
) -> bytes:
    msg = EmailMessage()
    msg["Message-ID"] = message_id
    msg["From"] = sender
    msg["To"] = "candidate@example.invalid"
    msg["Subject"] = subject
    msg["Date"] = date
    if dkim_domain:
        msg["DKIM-Signature"] = f"v=1; a=rsa-sha256; d={dkim_domain}; s=s1"
    if in_reply_to:
        msg["In-Reply-To"] = in_reply_to
    if references:
        msg["References"] = references
    msg.set_content(body)
    return msg.as_bytes()


def test_email_cli_e2e_dry_run_sync_events_stats_and_replay(tmp_path: Path) -> None:
    db_path = tmp_path / "jobs.db"
    email_cfg_path = tmp_path / "email.yaml"
    email_cfg_path.write_text(
        'imap_host: "imap.example.invalid"\nfolders:\n  - "INBOX"\n',
        encoding="utf-8",
    )

    repo = JobRepository(db_path)
    repo.upsert_new_job("backend-acme", "Acme", "Senior Backend Engineer", "https://boards.greenhouse.io/acme/1")
    repo.mark_ready_to_apply("backend-acme", 0.90, "a.tex", "a.pdf", "a" * 64)
    repo.upsert_new_job("staff-beta", "Beta", "Staff Engineer", "https://beta.example/jobs/2")
    repo.mark_ready_to_apply("staff-beta", 0.88, "b.tex", "b.pdf", "b" * 64)

    raw_messages = [
        _make_eml(
            message_id="<e2e-1@greenhouse.io>",
            sender="Acme Recruiting <no-reply@greenhouse.io>",
            dkim_domain="greenhouse.io",
            subject="Thank you for applying to Acme",
            body="We have received your application for Senior Backend Engineer.",
            date="Mon, 01 Dec 2026 10:00:00 +0000",
        ),
        _make_eml(
            message_id="<e2e-2@greenhouse.io>",
            sender="Acme Recruiting <no-reply@greenhouse.io>",
            dkim_domain="greenhouse.io",
            in_reply_to="<e2e-1@greenhouse.io>",
            references="<e2e-1@greenhouse.io>",
            subject="Update on your application at Acme",
            body="Unfortunately, we have decided not to move forward with your application.",
            date="Fri, 05 Dec 2026 10:00:00 +0000",
        ),
        _make_eml(
            message_id="<e2e-3-human@beta.example>",
            sender="recruiter@beta.example",
            subject="Conversa sobre Staff Engineer",
            body="Oi! Eu gostaria de conversar com voce na quinta-feira.",
            date="Sat, 06 Dec 2026 10:00:00 +0000",
        ),
        _make_eml(
            message_id="<e2e-4-alucinacao@unmatched.example>",
            sender="hr@unmatched.example",
            subject="Follow-up",
            body="Seguimos analisando internamente.",
            date="Sun, 07 Dec 2026 10:00:00 +0000",
        ),
    ]

    fake_provider = _FakeEmailProvider(raw_messages)
    fake_llm = _FakeEmailLLM()
    fake_rebase = _FakeRebaseClient()

    def email_factory(_cfg: EmailConfig) -> _FakeEmailProvider:
        return fake_provider

    app = create_app(
        rebase_factory=lambda: fake_rebase,
        llm_factory=lambda: fake_llm,
        email_client_factory=email_factory,
    )
    runner = CliRunner(env={"COLUMNS": "160"})

    # 1. inbox-sync --dry-run não persiste no banco nem toca no Rebase
    dry_res = runner.invoke(
        app,
        [
            "inbox-sync",
            "--dry-run",
            "--email-config",
            str(email_cfg_path),
            "--db-path",
            str(db_path),
        ],
    )
    assert dry_res.exit_code == 0, dry_res.output
    assert "DRY-RUN" in dry_res.output
    assert repo.list_email_messages() == []
    assert fake_rebase.updated_stages == []
    assert len(fake_llm.calls) == 2  # Apenas os 2 e-mails humanos ambíguos foram para Tier 2
    fake_llm.calls.clear()

    # 2. inbox-sync real (sem --sync-rebase): persiste e projeta, mas 0 chamadas ao Rebase
    sync_res = runner.invoke(
        app,
        [
            "inbox-sync",
            "--email-config",
            str(email_cfg_path),
            "--db-path",
            str(db_path),
        ],
    )
    assert sync_res.exit_code == 0, sync_res.output
    assert fake_rebase.updated_stages == []
    assert len(fake_llm.calls) == 2  # Apenas os 2 e-mails humanos ambíguos foram para Tier 2

    acme_job = repo.get_job("backend-acme")
    beta_job = repo.get_job("staff-beta")
    assert acme_job is not None and acme_job.stage == ApplicationStage.REJECTED
    assert acme_job.status == JobStatus.APPLIED
    assert beta_job is not None and beta_job.stage == ApplicationStage.INTERVIEW
    assert beta_job.status == JobStatus.APPLIED

    # 3. events com filtros (--category, --company, --needs-review, --unmatched)
    ev_rej = runner.invoke(
        app,
        ["events", "--category", "REJECTION", "--company", "Acme", "--db-path", str(db_path)],
    )
    assert ev_rej.exit_code == 0, ev_rej.output
    assert "REJECTION" in ev_rej.output
    assert "backend-acme" in ev_rej.output

    ev_review = runner.invoke(
        app,
        ["events", "--needs-review", "--unmatched", "--limit", "10", "--db-path", str(db_path)],
    )
    assert ev_review.exit_code == 0, ev_review.output
    assert "UnmatchedCo" in ev_review.output

    ev_bad = runner.invoke(app, ["events", "--category", "BOGUS", "--db-path", str(db_path)])
    assert ev_bad.exit_code == 1

    # 4. stats (destacando Contador de Rejeições, export Markdown e --json)
    tracker_md = tmp_path / "output" / "tracker.md"
    stats_res = runner.invoke(
        app,
        ["stats", "--export", str(tracker_md), "--db-path", str(db_path)],
    )
    assert stats_res.exit_code == 0, stats_res.output
    assert "Contador de Rejeições" in stats_res.output
    assert tracker_md.is_file()
    assert "Contador de Rejeições" in tracker_md.read_text(encoding="utf-8")

    stats_json_res = runner.invoke(app, ["stats", "--json", "--db-path", str(db_path)])
    assert stats_json_res.exit_code == 0, stats_json_res.output
    parsed_metrics = json.loads(stats_json_res.output)
    assert parsed_metrics["rejection_count"] == 1
    assert parsed_metrics["total_interviews"] == 1
    assert parsed_metrics["needs_review_count"] == 1

    # 5. inbox-replay e inbox-replay --reclassify
    replay_1 = runner.invoke(
        app,
        ["inbox-replay", "--email-config", str(email_cfg_path), "--db-path", str(db_path)],
    )
    assert replay_1.exit_code == 0, replay_1.output
    assert "state_sha256=" in replay_1.output

    replay_2 = runner.invoke(
        app,
        [
            "inbox-replay",
            "--reclassify",
            "--version-suffix",
            "r2",
            "--email-config",
            str(email_cfg_path),
            "--db-path",
            str(db_path),
        ],
    )
    assert replay_2.exit_code == 0, replay_2.output
    assert "4 reclassificadas" in replay_2.output


def test_email_cli_sync_rebase_opt_in_only(tmp_path: Path) -> None:
    db_path = tmp_path / "sync_rebase.db"
    email_cfg_path = tmp_path / "email.yaml"
    email_cfg_path.write_text('imap_host: "imap.example.invalid"\n', encoding="utf-8")

    repo = JobRepository(db_path)
    repo.upsert_new_job("backend-acme", "Acme", "Backend Eng", "https://boards.greenhouse.io/acme/1")

    raw_msg = _make_eml(
        message_id="<sr-1@greenhouse.io>",
        sender="Acme Recruiting <no-reply@greenhouse.io>",
        dkim_domain="greenhouse.io",
        subject="Update on your application at Acme",
        body="Unfortunately, we have decided not to move forward.",
        date="Thu, 24 Dec 2026 10:00:00 +0000",
    )

    fake_provider = _FakeEmailProvider([raw_msg])
    fake_rebase = _FakeRebaseClient()

    app = create_app(
        rebase_factory=lambda: fake_rebase,
        llm_factory=lambda: _FakeEmailLLM(),
        email_client_factory=lambda _cfg: fake_provider,
    )
    runner = CliRunner(env={"COLUMNS": "160"})

    res = runner.invoke(
        app,
        [
            "inbox-sync",
            "--sync-rebase",
            "--email-config",
            str(email_cfg_path),
            "--db-path",
            str(db_path),
        ],
    )
    assert res.exit_code == 0, res.output
    assert fake_rebase.external_calls == 1
    assert len(fake_rebase.updated_stages) == 1
    assert fake_rebase.updated_stages[0]["slug"] == "backend-acme"
    assert fake_rebase.updated_stages[0]["etapa"] == "encerrada"
