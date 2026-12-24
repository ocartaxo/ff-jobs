"""Golden Evaluation Harness (.eml), métricas por candidatura e sync Rebase (Etapa 4)."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from email.message import EmailMessage
from pathlib import Path
from typing import Any

import httpx
import pytest

from ff_jobs.config import EmailConfig
from ff_jobs.db import JobRepository
from ff_jobs.email_client import FetchedRawEmail, FolderFetchBatch, parse_raw_email
from ff_jobs.email_tracker import (
    classify_envelope,
    replay_projections,
    sync_events_to_rebase,
    sync_inbox,
)
from ff_jobs.metrics import (
    compute_funnel_metrics,
    export_funnel_metrics,
    format_funnel_metrics_json,
    format_funnel_metrics_markdown,
)
from ff_jobs.rebase import RebaseClient, RebaseInvalidParamsError
from ff_jobs.schemas import EmailCategory, EmailClassification

GOLDEN_DIR = Path(__file__).parent / "fixtures" / "eml_golden"


class _StaticProvider:
    def __init__(self, raw_messages: list[bytes]) -> None:
        self._raw = raw_messages

    def fetch_folder(
        self,
        folder: str,
        *,
        uidvalidity: int | None = None,
        last_uid: int = 0,
        since_days: int = 30,
        limit: int | None = None,
    ) -> FolderFetchBatch:
        msgs = tuple(
            FetchedRawEmail(uid=i + 1, folder=folder, raw_bytes=raw)
            for i, raw in enumerate(self._raw)
        )
        return FolderFetchBatch(
            folder=folder,
            uidvalidity=500,
            highest_uid=len(msgs),
            messages=msgs,
        )

    def close(self) -> None:
        pass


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


def test_golden_eml_evaluation_harness(tmp_path: Path) -> None:
    """Falha se Recall(INTERVIEW|OFFER) < 0.95, Precision(REJECTION) < 0.95 ou FPR(hard_neg) > 0."""
    manifest_path = GOLDEN_DIR / "manifest.json"
    assert manifest_path.is_file(), f"Manifesto ausente em {manifest_path}"

    manifest_data = json.loads(manifest_path.read_text(encoding="utf-8"))
    entries = manifest_data["fixtures"]
    assert len(entries) >= 15, f"Esperado >= 15 fixtures .eml, encontrados {len(entries)}"

    cfg = EmailConfig()
    repo = JobRepository(tmp_path / "golden.db")

    # Contadores de avaliação
    io_expected = 0
    io_recalled = 0
    rej_predicted = 0
    rej_true_positive = 0
    hard_neg_total = 0
    hard_neg_false_positive = 0

    forbidden_pii = (
        "secretAssessToken123",
        "+55 (11) 98765-4321",
        "newsSecret999",
        "123.456.789-01",
        "492817",
    )

    parsed_by_file: dict[str, Any] = {}

    for entry in entries:
        eml_path = GOLDEN_DIR / entry["file"]
        assert eml_path.is_file(), f"Fixture ausente: {eml_path}"
        expected = EmailCategory(entry["expected_category"])
        is_hard_neg = bool(entry["hard_negative"])

        envelope = parse_raw_email(eml_path.read_bytes(), repo=repo)
        repo.append_email_message(envelope)
        parsed_by_file[entry["file"]] = envelope

        # Zero vazamento de PII nas fixtures anonimizadas
        serialized_env = envelope.model_dump_json()
        for secret in forbidden_pii:
            assert secret not in serialized_env, f"PII {secret!r} vazou em {entry['file']}"

        pred = classify_envelope(envelope, config=cfg)

        if expected in (EmailCategory.INTERVIEW, EmailCategory.OFFER):
            io_expected += 1
            if pred.category == expected and not pred.needs_review:
                io_recalled += 1

        if pred.category == EmailCategory.REJECTION and not pred.needs_review:
            rej_predicted += 1
            if expected == EmailCategory.REJECTION:
                rej_true_positive += 1

        if is_hard_neg:
            hard_neg_total += 1
            if pred.category != EmailCategory.NOT_RECRUITMENT:
                hard_neg_false_positive += 1

    assert io_expected > 0
    assert rej_predicted > 0
    assert hard_neg_total > 0

    recall_interview_offer = io_recalled / io_expected
    precision_rejection = rej_true_positive / rej_predicted
    fpr_hard_negatives = hard_neg_false_positive / hard_neg_total

    assert recall_interview_offer >= 0.95, f"Recall(INTERVIEW|OFFER)={recall_interview_offer:.3f}"
    assert precision_rejection >= 0.95, f"Precision(REJECTION)={precision_rejection:.3f}"
    assert fpr_hard_negatives == 0.0, f"FPR(hard_negatives)={fpr_hard_negatives:.3f}"

    # Confirma encadeamento de thread entre confirmação inicial e resposta curta de rejeição
    assert (
        parsed_by_file["14_thread_short_reply_rejection.eml"].thread_root_id
        == parsed_by_file["01_ats_application_en_greenhouse.eml"].message_id
    )


def test_funnel_metrics_deduplication_ghosting_medians_and_exports(tmp_path: Path) -> None:
    cfg = EmailConfig()
    repo = JobRepository(tmp_path / "metrics.db")

    # 4 candidaturas distintas:
    # 1) job:acme-1 -> aplicada em 2026-11-01, recebe entrevista em 2026-11-03 (2d)
    #    e DUAS rejeições na mesma thread em 2026-11-06 (5d) e 2026-11-07 -> DEVE contar 1 rejeição!
    # 2) job:beta-1 -> aplicada em 2026-11-01, recebe oferta em 2026-11-05 (4d)
    # 3) job:ghost-old -> aplicada em 2026-11-01, sem resposta (> 30d em 2026-12-24 -> ghosted!)
    # 4) job:recent-1 -> aplicada em 2026-12-10, sem resposta (14d em 2026-12-24 -> NÃO ghosted!)
    repo.upsert_new_job("acme-1", "Acme", "Backend Eng", "https://boards.greenhouse.io/acme/1")
    repo.upsert_new_job("beta-1", "Beta", "Staff Eng", "https://boards.greenhouse.io/beta/2")
    repo.upsert_new_job("ghost-old", "GhostCo", "Platform Eng", "https://ghostco.io/jobs/3")
    repo.upsert_new_job("recent-1", "RecentCo", "Go Eng", "https://recentco.io/jobs/4")

    # Marca ghost-old e recent-1 como APPLIED com datas controladas
    with repo.transaction() as conn:
        conn.execute(
            "UPDATE jobs SET status='APPLIED', applied_at=? WHERE slug=?",
            ("2026-11-01T10:00:00+00:00", "ghost-old"),
        )
        conn.execute(
            "UPDATE jobs SET status='APPLIED', applied_at=? WHERE slug=?",
            ("2026-12-10T10:00:00+00:00", "recent-1"),
        )

    raw_emails = [
        _make_eml(
            message_id="<acme-app@gh.io>",
            sender="Acme Recruiting <no-reply@greenhouse.io>",
            dkim_domain="greenhouse.io",
            subject="Thank you for applying to Acme",
            body="We have received your application for Backend Eng.",
            date="Sun, 01 Nov 2026 10:00:00 +0000",
        ),
        _make_eml(
            message_id="<acme-int@gh.io>",
            sender="Acme Recruiting <no-reply@greenhouse.io>",
            dkim_domain="greenhouse.io",
            in_reply_to="<acme-app@gh.io>",
            references="<acme-app@gh.io>",
            subject="Interview Invitation - Backend Eng",
            body="We would like to invite you to interview.",
            date="Tue, 03 Nov 2026 10:00:00 +0000",
        ),
        _make_eml(
            message_id="<acme-rej-1@gh.io>",
            sender="Acme Recruiting <no-reply@greenhouse.io>",
            dkim_domain="greenhouse.io",
            in_reply_to="<acme-int@gh.io>",
            references="<acme-app@gh.io> <acme-int@gh.io>",
            subject="Re: Update",
            body="Unfortunately, we have decided not to move forward.",
            date="Fri, 06 Nov 2026 10:00:00 +0000",
        ),
        # Segunda rejeição na MESMA thread (não pode duplicar rejection_count!)
        _make_eml(
            message_id="<acme-rej-2@gh.io>",
            sender="Acme Recruiting <no-reply@greenhouse.io>",
            dkim_domain="greenhouse.io",
            in_reply_to="<acme-rej-1@gh.io>",
            references="<acme-app@gh.io> <acme-int@gh.io> <acme-rej-1@gh.io>",
            subject="Re: Update",
            body="Confirming we will not be proceeding with your application.",
            date="Sat, 07 Nov 2026 10:00:00 +0000",
        ),
        _make_eml(
            message_id="<beta-app@gh.io>",
            sender="Beta Recruiting <no-reply@greenhouse.io>",
            dkim_domain="greenhouse.io",
            subject="Thank you for applying to Beta",
            body="We received your application for Staff Eng.",
            date="Sun, 01 Nov 2026 10:00:00 +0000",
        ),
        _make_eml(
            message_id="<beta-offer@gh.io>",
            sender="Beta Recruiting <no-reply@greenhouse.io>",
            dkim_domain="greenhouse.io",
            in_reply_to="<beta-app@gh.io>",
            references="<beta-app@gh.io>",
            subject="Official Job Offer - Beta",
            body="We are pleased to offer you the position of Staff Eng.",
            date="Thu, 05 Nov 2026 10:00:00 +0000",
        ),
    ]

    sync_inbox(repo, _StaticProvider(raw_emails), cfg)
    replay_projections(repo, config=cfg)

    # Adiciona 1 evento needs_review=True que NÃO deve inflar rejeições
    review_env = parse_raw_email(
        _make_eml(
            message_id="<ambig@unknown.io>",
            sender="hr@unknown.io",
            subject="Follow up",
            body="Maybe later.",
            date="Sun, 15 Nov 2026 10:00:00 +0000",
        )
    )
    repo.append_email_message(review_env)
    repo.record_email_classification(
        review_env.message_id,
        EmailClassification(
            category=EmailCategory.REJECTION,
            classifier_source="llm",
            classifier_version="llm-v1",
            evidence_quote="hallucinated",
            confidence=0.40,
            needs_review=True,
        ),
        application_key="unmatched:unknown:eng",
    )

    now_ref = datetime(2026, 12, 24, 10, 0, 0, tzinfo=UTC)
    metrics = compute_funnel_metrics(repo, ghosted_after_days=30, now=now_ref)

    assert metrics.total_applications == 4
    assert metrics.total_responses == 2  # Acme + Beta
    assert metrics.total_interviews == 1  # Acme
    assert metrics.total_offers == 1  # Beta
    assert metrics.rejection_count == 1  # 2 rejeições na thread Acme -> conta 1!
    assert metrics.ghosted_count == 1  # Apenas ghost-old (>30d), recent-1 (14d) não!
    assert metrics.needs_review_count == 1

    assert metrics.response_rate == pytest.approx(0.5)
    assert metrics.interview_rate == pytest.approx(0.25)
    assert metrics.offer_rate == pytest.approx(0.25)
    assert metrics.rejection_rate == pytest.approx(0.25)
    # Respostas: Acme = 2.0d, Beta = 4.0d -> mediana = 3.0d
    assert metrics.median_days_to_response == pytest.approx(3.0)
    # Rejeições: Acme = 5.0d -> mediana = 5.0d
    assert metrics.median_days_to_rejection == pytest.approx(5.0)
    assert {c.company for c in metrics.by_company} == {"Acme", "Beta", "GhostCo", "RecentCo"}

    md_text = format_funnel_metrics_markdown(metrics)
    assert "Contador de Rejeições" in md_text
    assert "| Acme |" in md_text

    json_text = format_funnel_metrics_json(metrics)
    parsed_json = json.loads(json_text)
    assert parsed_json["rejection_count"] == 1
    assert parsed_json["ghosted_count"] == 1

    md_out = export_funnel_metrics(metrics, tmp_path / "exports" / "tracker.md")
    json_out = export_funnel_metrics(metrics, tmp_path / "exports" / "tracker.json")
    assert md_out.is_file() and "Contador de Rejeições" in md_out.read_text(encoding="utf-8")
    assert json_out.is_file()
    assert json.loads(json_out.read_text(encoding="utf-8"))["total_offers"] == 1


def test_rebase_external_jobs_update_stage_and_opt_in_sync_rebase(tmp_path: Path) -> None:
    cfg = EmailConfig()
    repo = JobRepository(tmp_path / "rebase_sync.db")
    repo.upsert_new_job("job-interview", "Acme", "Backend Eng", "https://boards.greenhouse.io/acme/1")
    repo.upsert_new_job("job-offer", "Beta", "Staff Eng", "https://boards.greenhouse.io/beta/2")
    repo.upsert_new_job("job-rejected", "Gamma", "Go Eng", "https://boards.greenhouse.io/gamma/3")

    put_calls: list[tuple[str, dict[str, Any]]] = []
    sleeps: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and request.url.path == "/api/v1/eu/externas":
            return httpx.Response(
                200,
                json={
                    "data": [
                        {
                            "id": "ext-10",
                            "empresa": "Nubank",
                            "titulo": "Principal Engineer",
                            "url": "https://boards.greenhouse.io/nubank/10",
                        }
                    ]
                },
            )
        if request.method == "PUT" and request.url.path.startswith("/api/v1/eu/vagas/"):
            raw_text = request.content.decode("utf-8")
            assert "versao_do_cv" not in raw_text
            body = json.loads(raw_text)
            put_calls.append((request.url.path, body))
            return httpx.Response(
                200,
                headers={"X-RateLimit-Remaining": "1", "X-RateLimit-Reset": "2"},
                json={"data": {"ok": True}},
            )
        return httpx.Response(404, json={"error": {"code": "not_found", "message": "404"}})

    with RebaseClient(
        api_token="rbj_test",
        transport=httpx.MockTransport(handler),
        sleep_fn=sleeps.append,
    ) as client:
        # 1. GET /api/v1/eu/externas
        externals = client.get_external_jobs()
        assert len(externals) == 1
        assert externals[0]["empresa"] == "Nubank"

        # 2. update_job_stage bloqueia versao_do_cv e etapas inválidas
        with pytest.raises(RebaseInvalidParamsError, match="versao_do_cv"):
            client.update_job_stage("job-interview", "processo", versao_do_cv="v1")
        with pytest.raises(RebaseInvalidParamsError, match="Etapa remota inválida"):
            client.update_job_stage("job-interview", "etapa_invalida")

        # 3. sync_inbox SEM --sync-rebase (padrão sync_rebase=False) -> ZERO PUTs no Rebase!
        emails = [
            _make_eml(
                message_id="<s-int@gh.io>",
                sender="Acme Recruiting <no-reply@greenhouse.io>",
                dkim_domain="greenhouse.io",
                subject="Interview Invitation - Backend Eng at Acme",
                body="We invite you to interview for Backend Eng.",
                date="Mon, 21 Dec 2026 10:00:00 +0000",
            ),
            _make_eml(
                message_id="<s-off@gh.io>",
                sender="Beta Recruiting <no-reply@greenhouse.io>",
                dkim_domain="greenhouse.io",
                subject="Official Job Offer - Staff Eng at Beta",
                body="We are pleased to offer you the position of Staff Eng.",
                date="Tue, 22 Dec 2026 10:00:00 +0000",
            ),
            _make_eml(
                message_id="<s-rej@gh.io>",
                sender="Gamma Recruiting <no-reply@greenhouse.io>",
                dkim_domain="greenhouse.io",
                subject="Update on your application at Gamma",
                body="Unfortunately we have decided not to move forward.",
                date="Wed, 23 Dec 2026 10:00:00 +0000",
            ),
        ]
        report_no_sync = sync_inbox(
            repo,
            _StaticProvider(emails),
            cfg,
            sync_rebase=False,
            rebase_client=client,
        )
        assert report_no_sync.rebase_synced_jobs == 0
        assert put_calls == []

        # Adiciona um evento com needs_review=True (não pode ser sincronizado)
        review_env = parse_raw_email(
            _make_eml(
                message_id="<s-rev@gh.io>",
                sender="Acme <hr@acme.io>",
                subject="Maybe offer",
                body="Let's talk",
                date="Thu, 24 Dec 2026 10:00:00 +0000",
            )
        )
        repo.append_email_message(review_env)
        repo.record_email_classification(
            review_env.message_id,
            EmailClassification(
                category=EmailCategory.OFFER,
                classifier_source="llm",
                classifier_version="llm-v1",
                evidence_quote="fake",
                confidence=0.50,
                needs_review=True,
            ),
            application_key="job:job-interview",
            job_slug="job-interview",
        )

        # 4. Acionado explicitamente via sync_events_to_rebase (equivalente a --sync-rebase)
        sync_rep = sync_events_to_rebase(repo, client)
        assert sync_rep.synced_jobs == 3
        assert sync_rep.skipped_needs_review == 1
        assert set(sync_rep.updated_slugs) == {"job-interview", "job-offer", "job-rejected"}

        by_path = dict(put_calls)
        assert by_path["/api/v1/eu/vagas/job-interview"]["etapa"] == "processo"
        assert by_path["/api/v1/eu/vagas/job-offer"]["etapa"] == "oferta"
        assert by_path["/api/v1/eu/vagas/job-rejected"]["etapa"] == "encerrada"
        assert sleeps, "Esperava desaceleração proativa do rate limit 60 req/min."

        # 5. Segunda execução é idempotente (synced_remote=1 impede PUTs duplicados)
        put_calls.clear()
        sync_rep_2 = sync_events_to_rebase(repo, client)
        assert sync_rep_2.synced_jobs == 0
        assert put_calls == []
