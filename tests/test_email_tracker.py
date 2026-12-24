"""Testes do classificador híbrido, grounding fail-closed, reconciliação e replay (Etapa 3)."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from email.message import EmailMessage
from pathlib import Path
from typing import Any

import httpx
import pytest

from ff_jobs.config import EmailConfig
from ff_jobs.db import JobRepository, JobStatus
from ff_jobs.email_client import FetchedRawEmail, FolderFetchBatch, parse_raw_email
from ff_jobs.email_tracker import (
    classify_deterministic,
    classify_envelope,
    inbox_replay,
    replay_projections,
    resolve_application,
    sync_inbox,
    verify_evidence_quote,
)
from ff_jobs.llm import StructuredHTTPLLMClient
from ff_jobs.schemas import (
    ApplicationStage,
    EmailCategory,
    EmailClassification,
    RawEmailEnvelope,
)


class FakeEmailProvider:
    """Provedor de e-mail em memória para testes de `sync_inbox`."""

    def __init__(self, raw_messages: Sequence[bytes], *, uidvalidity: int = 1001) -> None:
        self._raw_messages = list(raw_messages)
        self._uidvalidity = uidvalidity

    def fetch_folder(
        self,
        folder: str,
        *,
        uidvalidity: int | None = None,
        last_uid: int = 0,
        since_days: int = 30,
        limit: int | None = None,
    ) -> FolderFetchBatch:
        items = [
            FetchedRawEmail(uid=idx + 1, folder=folder, raw_bytes=raw)
            for idx, raw in enumerate(self._raw_messages)
        ]
        if uidvalidity == self._uidvalidity and last_uid > 0:
            items = [item for item in items if (item.uid or 0) > last_uid]
        if limit is not None:
            items = items[:limit]
        base_uid = last_uid if uidvalidity == self._uidvalidity else 0
        highest = max([base_uid, *(i.uid or 0 for i in items)])
        return FolderFetchBatch(
            folder=folder,
            uidvalidity=self._uidvalidity,
            highest_uid=highest,
            messages=tuple(items),
        )

    def close(self) -> None:
        pass


class RecordingFakeLLM:
    """Fake de `EmailClassifierLLM` configurável para testar Tier 2 e grounding."""

    def __init__(
        self,
        responder: Any,
    ) -> None:
        self._responder = responder
        self.calls: list[dict[str, Any]] = []

    def classify_recruitment_email(
        self,
        *,
        envelope: RawEmailEnvelope,
        thread_context: Sequence[Mapping[str, Any]] = (),
        known_companies: Sequence[str] = (),
    ) -> EmailClassification:
        self.calls.append(
            {
                "message_id": envelope.message_id,
                "thread_context": list(thread_context),
                "known_companies": list(known_companies),
            }
        )
        return self._responder(envelope, thread_context, known_companies)


def _make_eml(
    *,
    message_id: str,
    sender: str,
    subject: str,
    body: str,
    date: str,
    in_reply_to: str | None = None,
    references: str | None = None,
    dkim_domain: str | None = None,
    return_path: str | None = None,
    list_unsubscribe: str | None = None,
    ics_bytes: bytes | None = None,
) -> bytes:
    msg = EmailMessage()
    msg["Message-ID"] = message_id
    msg["From"] = sender
    msg["To"] = "candidate@example.com"
    msg["Subject"] = subject
    msg["Date"] = date
    if in_reply_to:
        msg["In-Reply-To"] = in_reply_to
    if references:
        msg["References"] = references
    if dkim_domain:
        msg["DKIM-Signature"] = f"v=1; a=rsa-sha256; d={dkim_domain}; s=s1"
    if return_path:
        msg["Return-Path"] = return_path
    if list_unsubscribe:
        msg["List-Unsubscribe"] = list_unsubscribe
    msg.set_content(body)
    if ics_bytes is not None:
        msg.add_attachment(
            ics_bytes,
            maintype="text",
            subtype="calendar",
            filename="invite.ics",
        )
    return msg.as_bytes()


@pytest.mark.parametrize(
    ("provider", "model", "expected_path_substr"),
    [
        ("openai", "gpt-4o-mini", "/chat/completions"),
        ("gemini", "gemini-4-neon", ":generateContent"),
        ("claude", "claude-sonnet-5-6", "/v1/messages"),
        ("ollama", "llama3.2", "/api/chat"),
    ],
)
def test_llm_classify_recruitment_email_all_providers_temp_zero_and_pii_safe(
    provider: str,
    model: str,
    expected_path_substr: str,
) -> None:
    captured_requests: list[tuple[str, dict[str, Any]]] = []

    llm_json = {
        "category": "INTERVIEW",
        "evidence_quote": "Would you be free next Tuesday for a chat?",
        "confidence": 0.91,
        "company": "Acme",
        "role": "Senior Backend Engineer",
        "event_date": "2026-12-29T15:00:00Z",
        "next_step": "Reply with availability",
    }

    def handler(request: httpx.Request) -> httpx.Response:
        body_dict = json.loads(request.content.decode("utf-8"))
        captured_requests.append((str(request.url), body_dict))
        raw_text = json.dumps(llm_json)
        if provider == "openai":
            return httpx.Response(200, json={"choices": [{"message": {"content": raw_text}}]})
        if provider == "gemini":
            return httpx.Response(
                200,
                json={"candidates": [{"content": {"parts": [{"text": raw_text}]}}]},
            )
        if provider == "claude":
            return httpx.Response(200, json={"content": [{"type": "text", "text": raw_text}]})
        return httpx.Response(200, json={"message": {"content": raw_text}})

    transport = httpx.MockTransport(handler)
    client = StructuredHTTPLLMClient(
        provider=provider,  # type: ignore[arg-type]
        api_key="test-key" if provider != "ollama" else None,
        model=model,
        temperature=0.7,  # classify_recruitment_email DEVE forçar temperature=0.0
        transport=transport,
    )
    try:
        envelope = RawEmailEnvelope(
            message_id="<ambig-1@acme.com>",
            sender="maria@acme.com",
            subject="Quick chat about backend role",
            received_at="2026-12-24T12:00:00+00:00",
            # Mesmo se alguém passar PII bruto diretamente, llm.py aplica scrub_pii defensivo
            body_sanitized=(
                "Hi! Would you be free next Tuesday for a chat? "
                "CPF 123.456.789-01 https://acme.com/auth?token=leakSecret99"
            ),
            raw_sha256="a" * 64,
        )
        result = client.classify_recruitment_email(
            envelope=envelope,
            thread_context=[{"snippet": "Earlier call +55 (11) 98765-4321"}],
            known_companies=["Acme", "Beta"],
        )
    finally:
        client.close()

    assert result.category == EmailCategory.INTERVIEW
    assert result.classifier_source == "llm"
    assert result.prompt_sha256 is not None and len(result.prompt_sha256) == 64
    assert len(captured_requests) == 1

    url_called, payload_sent = captured_requests[0]
    assert expected_path_substr in url_called
    serialized_req = json.dumps(payload_sent)
    assert "123.456.789-01" not in serialized_req
    assert "leakSecret99" not in serialized_req
    assert "+55 (11) 98765-4321" not in serialized_req

    if provider == "openai":
        assert payload_sent["temperature"] == 0.0
        assert payload_sent["response_format"]["json_schema"]["strict"] is True
    elif provider == "gemini":
        assert payload_sent["generationConfig"]["temperature"] == 0.0
        assert "responseJsonSchema" in payload_sent["generationConfig"]
    elif provider == "claude":
        assert payload_sent["temperature"] == 0.0
        assert payload_sent["output_config"]["format"]["type"] == "json_schema"
    else:
        assert payload_sent["options"]["temperature"] == 0.0
        assert isinstance(payload_sent["format"], dict)


def test_tier1_deterministic_zero_llm_tokens() -> None:
    cfg = EmailConfig()
    never_called_llm = RecordingFakeLLM(
        lambda *_args: pytest.fail("Tier 2 LLM não deveria ser chamado para casos Tier 1")
    )

    samples = [
        (
            _make_eml(
                message_id="<t1-app@gh.io>",
                sender="Acme Recruiting <no-reply@greenhouse.io>",
                dkim_domain="greenhouse.io",
                subject="Thank you for applying to Acme",
                body="We have received your application for Senior Backend Engineer.",
                date="Thu, 24 Dec 2026 09:00:00 +0000",
            ),
            EmailCategory.APPLICATION_SENT,
        ),
        (
            _make_eml(
                message_id="<t1-rej@gh.io>",
                sender="Acme Recruiting <no-reply@greenhouse.io>",
                dkim_domain="greenhouse.io",
                subject="Update on your application",
                body=(
                    "Thank you for applying to Acme. Unfortunately, we have decided not to "
                    "move forward with your application at this time."
                ),
                date="Thu, 24 Dec 2026 10:00:00 +0000",
            ),
            EmailCategory.REJECTION,
        ),
        (
            _make_eml(
                message_id="<t1-ics-req@acme.com>",
                sender="maria@acme.com",
                subject="Technical Interview",
                body="Looking forward to speaking.",
                date="Thu, 24 Dec 2026 11:00:00 +0000",
                ics_bytes=(
                    b"BEGIN:VCALENDAR\r\nMETHOD:REQUEST\r\nBEGIN:VEVENT\r\n"
                    b"SUMMARY:Backend Interview - Acme\r\nDTSTART:20261228T150000Z\r\n"
                    b"STATUS:CONFIRMED\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n"
                ),
            ),
            EmailCategory.INTERVIEW,
        ),
        (
            _make_eml(
                message_id="<t1-ics-cancel@acme.com>",
                sender="maria@acme.com",
                subject="Canceled: Technical Interview",
                body="We need to reschedule.",
                date="Thu, 24 Dec 2026 12:00:00 +0000",
                ics_bytes=(
                    b"BEGIN:VCALENDAR\r\nMETHOD:CANCEL\r\nBEGIN:VEVENT\r\n"
                    b"SUMMARY:Backend Interview - Acme\r\nSTATUS:CANCELLED\r\n"
                    b"END:VEVENT\r\nEND:VCALENDAR\r\n"
                ),
            ),
            EmailCategory.OTHER_UPDATE,
        ),
        (
            _make_eml(
                message_id="<t1-assess@hackerrank.com>",
                sender="HackerRank <support@hackerrank.com>",
                dkim_domain="hackerrank.com",
                subject="Coding Challenge for Acme",
                body="Please complete your online assessment within 72 hours.",
                date="Thu, 24 Dec 2026 13:00:00 +0000",
            ),
            EmailCategory.ASSESSMENT,
        ),
        (
            _make_eml(
                message_id="<t1-otp@bank.com>",
                sender="security@bank.com",
                subject="Your verification code",
                body="Your verification code is 123456. Do not share it.",
                date="Thu, 24 Dec 2026 14:00:00 +0000",
            ),
            EmailCategory.NOT_RECRUITMENT,
        ),
    ]

    for raw_bytes, expected_cat in samples:
        env = parse_raw_email(raw_bytes)
        res = classify_envelope(env, config=cfg, llm_client=never_called_llm)
        assert res.category == expected_cat
        assert res.classifier_source == "deterministic"
        assert res.needs_review is False

    assert never_called_llm.calls == []


def test_tier2_rejects_hallucinated_evidence_quote_and_low_confidence(tmp_path: Path) -> None:
    cfg = EmailConfig(min_confidence=0.75)
    repo = JobRepository(tmp_path / "grounding.db")
    repo.upsert_new_job("backend-acme", "Acme", "Senior Backend Engineer", "https://acme.com/jobs/1")
    repo.mark_ready_to_apply("backend-acme", 0.90, "a.tex", "a.pdf", "f" * 64)

    ambiguous_raw = _make_eml(
        message_id="<human-1@acme.com>",
        sender="ana@acme.com",
        subject="Seguindo nossa conversa",
        body="Oi! O time gostou muito do seu perfil e quer alinhar os próximos passos.",
        date="Thu, 24 Dec 2026 14:00:00 +0000",
    )
    envelope = parse_raw_email(ambiguous_raw)
    assert classify_deterministic(envelope, cfg) is None

    # Caso 1: LLM alucina `evidence_quote` que não existe no texto sanitizado -> fail-closed!
    hallucinating_llm = RecordingFakeLLM(
        lambda env, _ctx, _co: EmailClassification(
            category=EmailCategory.OFFER,
            classifier_source="llm",
            classifier_version="llm-v1:fake",
            evidence_quote="We are thrilled to extend a formal job offer of $200k",
            confidence=0.99,
            company="Acme",
            role="Senior Backend Engineer",
        )
    )
    hallucinated = classify_envelope(envelope, config=cfg, llm_client=hallucinating_llm)
    assert verify_evidence_quote(hallucinated.evidence_quote, envelope) is False
    assert hallucinated.needs_review is True

    # Persiste e verifica que replay_projections NÃO projeta etapa quando needs_review=True
    repo.append_email_message(envelope)
    repo.record_email_classification(
        envelope.message_id,
        hallucinated,
        application_key="job:backend-acme",
        job_slug="backend-acme",
    )
    replay_projections(repo, config=cfg)
    job_after_hallucination = repo.get_job("backend-acme")
    assert job_after_hallucination is not None
    assert job_after_hallucination.stage is None
    assert job_after_hallucination.status == JobStatus.READY_TO_APPLY

    # Caso 2: Citação literal válida, mas confiança < min_confidence (0.75) -> needs_review=True
    low_conf_llm = RecordingFakeLLM(
        lambda env, _ctx, _co: EmailClassification(
            category=EmailCategory.INTERVIEW,
            classifier_source="llm",
            classifier_version="llm-v1:lowconf",
            evidence_quote="O time gostou muito do seu perfil e quer alinhar os próximos passos",
            confidence=0.62,
            company="Acme",
            role="Senior Backend Engineer",
        )
    )
    low_conf = classify_envelope(envelope, config=cfg, llm_client=low_conf_llm)
    assert verify_evidence_quote(low_conf.evidence_quote, envelope) is True
    assert low_conf.needs_review is True

    # Caso 3: Citação literal válida + confiança >= 0.75 -> projeta stage e promove para APPLIED
    grounded_llm = RecordingFakeLLM(
        lambda env, _ctx, _co: EmailClassification(
            category=EmailCategory.INTERVIEW,
            classifier_source="llm",
            classifier_version="llm-v1:grounded",
            evidence_quote="O time gostou muito do seu perfil e quer alinhar os próximos passos",
            confidence=0.89,
            company="Acme",
            role="Senior Backend Engineer",
        )
    )
    grounded = classify_envelope(envelope, config=cfg, llm_client=grounded_llm)
    assert grounded.needs_review is False
    repo.record_email_classification(
        envelope.message_id,
        grounded,
        application_key="job:backend-acme",
        job_slug="backend-acme",
    )
    replay_projections(repo, config=cfg)
    job_after_grounded = repo.get_job("backend-acme")
    assert job_after_grounded is not None
    assert job_after_grounded.stage == ApplicationStage.INTERVIEW
    assert job_after_grounded.status == JobStatus.APPLIED


def test_order_invariance_with_shuffled_thread_duplicates_and_replay(tmp_path: Path) -> None:
    """Prova invariância de ordem: permutações + duplicatas + replay produzem o mesmo sha256."""
    cfg = EmailConfig()

    # Thread de 4 mensagens para `backend-acme` onde a mensagem 4 (rejeição) é resposta curta
    # sem citar a empresa no assunto/corpo — precisa herdar o `job_slug` da thread!
    m1_applied = _make_eml(
        message_id="<thr-1@greenhouse.io>",
        sender="Acme Recruiting <no-reply@greenhouse.io>",
        dkim_domain="greenhouse.io",
        subject="Thank you for applying for Senior Backend Engineer at Acme",
        body="We have received your application for Senior Backend Engineer at Acme.",
        date="Mon, 21 Dec 2026 10:00:00 +0000",
    )
    m2_assessment = _make_eml(
        message_id="<thr-2@hackerrank.com>",
        in_reply_to="<thr-1@greenhouse.io>",
        references="<thr-1@greenhouse.io>",
        sender="HackerRank <support@hackerrank.com>",
        dkim_domain="hackerrank.com",
        subject="Re: Senior Backend Engineer",
        body="Please complete your coding challenge within 48 hours.",
        date="Tue, 22 Dec 2026 10:00:00 +0000",
    )
    m3_interview = _make_eml(
        message_id="<thr-3@acme.com>",
        in_reply_to="<thr-2@hackerrank.com>",
        references="<thr-1@greenhouse.io> <thr-2@hackerrank.com>",
        sender="maria@acme.com",
        subject="Re: Technical Chat",
        body="See calendar invite attached.",
        date="Wed, 23 Dec 2026 10:00:00 +0000",
        ics_bytes=(
            b"BEGIN:VCALENDAR\r\nMETHOD:REQUEST\r\nBEGIN:VEVENT\r\n"
            b"SUMMARY:Technical Interview\r\nDTSTART:20261227T140000Z\r\n"
            b"STATUS:CONFIRMED\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n"
        ),
    )
    m4_rejection = _make_eml(
        message_id="<thr-4@greenhouse.io>",
        in_reply_to="<thr-3@acme.com>",
        references="<thr-1@greenhouse.io> <thr-2@hackerrank.com> <thr-3@acme.com>",
        sender="no-reply@greenhouse.io",
        dkim_domain="greenhouse.io",
        subject="Re: Update",
        body="Unfortunately, we have decided not to move forward with your application.",
        date="Thu, 24 Dec 2026 10:00:00 +0000",
    )

    permutations = {
        "chronological": [m1_applied, m2_assessment, m3_interview, m4_rejection],
        "reverse": [m4_rejection, m3_interview, m2_assessment, m1_applied],
        "scrambled": [m3_interview, m1_applied, m4_rejection, m2_assessment],
        "scrambled_with_duplicates": [
            m3_interview,
            m1_applied,
            m3_interview,
            m4_rejection,
            m2_assessment,
            m1_applied,
            m4_rejection,
        ],
    }

    hashes: dict[str, str] = {}

    for label, batch in permutations.items():
        repo = JobRepository(tmp_path / f"{label}.db")
        repo.upsert_new_job(
            "backend-acme",
            "Acme",
            "Senior Backend Engineer",
            "https://boards.greenhouse.io/acme/jobs/123",
        )
        repo.mark_ready_to_apply("backend-acme", 0.92, "a.tex", "a.pdf", "c" * 64)

        provider = FakeEmailProvider(batch)
        sync_inbox(repo, provider, cfg)
        replay = replay_projections(repo, config=cfg)

        hashes[label] = replay.state_sha256

        job = repo.get_job("backend-acme")
        assert job is not None
        assert job.status == JobStatus.APPLIED
        assert job.stage == ApplicationStage.REJECTED
        assert job.stage_updated_at == "2026-12-24T10:00:00+00:00"

        all_cls = repo.list_email_classifications(latest_only=True)
        assert len(all_cls) == 4
        assert all(c.job_slug == "backend-acme" for c in all_cls)
        assert all(c.application_key == "job:backend-acme" for c in all_cls)

    assert len(set(hashes.values())) == 1, f"Hashes divergiram entre permutações: {hashes}"


def test_resolve_application_by_apply_url_domain_and_external_jobs(tmp_path: Path) -> None:
    cfg = EmailConfig()
    repo = JobRepository(tmp_path / "reconcile.db")
    repo.upsert_new_job(
        "staff-fintechx",
        "FintechX Tecnologia Ltda",
        "Staff Go Engineer",
        "https://careers.fintechx.io/openings/42",
    )
    jobs = repo.list_jobs()

    # 1. Match por domínio corporativo de `apply_url` mesmo sem `company` preenchido
    env_domain = parse_raw_email(
        _make_eml(
            message_id="<fx-1@fintechx.io>",
            sender="talent@fintechx.io",
            subject="Staff Go Engineer Interview",
            body="Let's schedule your interview.",
            date="Thu, 24 Dec 2026 10:00:00 +0000",
        )
    )
    cls_no_company = EmailClassification(
        category=EmailCategory.INTERVIEW,
        classifier_source="llm",
        classifier_version="llm-v1",
        evidence_quote="Let's schedule your interview.",
        confidence=0.90,
        company=None,
        role="Staff Go Engineer",
    )
    res_domain = resolve_application(env_domain, cls_no_company, jobs=jobs, config=cfg)
    assert res_domain.job_slug == "staff-fintechx"
    assert res_domain.application_key == "job:staff-fintechx"

    # 2. Match contra vagas externas (`GET /api/v1/eu/externas`)
    env_ext = parse_raw_email(
        _make_eml(
            message_id="<nu-1@greenhouse.io>",
            sender="Nubank Recruiting <no-reply@greenhouse.io>",
            dkim_domain="greenhouse.io",
            subject="Thank you for applying to Nubank",
            body="We received your application for Principal Engineer.",
            date="Thu, 24 Dec 2026 11:00:00 +0000",
        )
    )
    cls_ext = classify_deterministic(env_ext, cfg)
    assert cls_ext is not None
    res_ext = resolve_application(
        env_ext,
        cls_ext,
        jobs=jobs,
        config=cfg,
        external_jobs=[
            {
                "id": "ext-nubank-99",
                "empresa": "Nubank",
                "titulo": "Principal Engineer",
                "url": "https://boards.greenhouse.io/nubank/jobs/99",
            }
        ],
    )
    assert res_ext.job_slug is None
    assert res_ext.application_key == "ext:ext-nubank-99"


def test_sync_inbox_dry_run_and_inbox_replay_reclassify(tmp_path: Path) -> None:
    cfg = EmailConfig()
    repo = JobRepository(tmp_path / "sync_replay.db")
    repo.upsert_new_job("backend-acme", "Acme", "Senior Backend Engineer", "https://acme.com/1")

    raw_msg = _make_eml(
        message_id="<dry-1@greenhouse.io>",
        sender="Acme Recruiting <no-reply@greenhouse.io>",
        dkim_domain="greenhouse.io",
        subject="Thank you for applying to Acme",
        body="We have received your application for Senior Backend Engineer.",
        date="Thu, 24 Dec 2026 09:00:00 +0000",
    )
    provider = FakeEmailProvider([raw_msg])

    # dry_run=True não persiste nada no SQLite
    dry_report = sync_inbox(repo, provider, cfg, dry_run=True)
    assert dry_report.dry_run is True
    assert dry_report.messages_fetched == 1
    assert len(dry_report.preview_events) == 1
    assert repo.list_email_messages() == []
    assert repo.list_email_classifications() == []
    assert repo.get_email_sync_state("INBOX") is None

    # Execução real persiste mensagem, classificação, cursor e projeção
    live_report = sync_inbox(repo, provider, cfg, dry_run=False)
    assert live_report.messages_inserted == 1
    assert live_report.stages_projected == 1
    sync_state = repo.get_email_sync_state("INBOX")
    assert sync_state is not None and sync_state.last_uid == 1

    # inbox_replay com reclassify=True grava nova versão preservando a anterior
    replay_v2 = inbox_replay(repo, cfg, reclassify=True, version_suffix="v2")
    assert replay_v2.reclassified_count == 1
    assert replay_v2.jobs_projected == 1
    versions = [c.classifier_version for c in repo.list_email_classifications()]
    assert versions == ["det-v1", "det-v1-v2"]
