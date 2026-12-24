"""Testes do conector IMAP read-only, parser RFC 5322/.ics, PII scrubber e threading (Etapa 2)."""

from __future__ import annotations

import imaplib
import re
from collections import deque
from datetime import UTC, datetime
from email.message import EmailMessage
from pathlib import Path

import pytest

from ff_jobs.config import EmailConfig
from ff_jobs.db import JobRepository
from ff_jobs.email_client import (
    IMAPEmailClient,
    detect_bulk_noise,
    is_bulk_noise,
    parse_ics_calendar,
    parse_raw_email,
    resolve_thread_root_id,
    scrub_pii,
)

_FORBIDDEN_IMAP_COMMANDS = frozenset(
    {"STORE", "EXPUNGE", "MOVE", "COPY", "DELETE", "APPEND", "CREATE", "RENAME", "SELECT", "CLOSE"}
)


class WireCapturingIMAP4(imaplib.IMAP4):
    """Implementação in-memory de `imaplib.IMAP4` que captura cada linha enviada no fio."""

    def __init__(
        self,
        host: str,
        port: int,
        *,
        uidvalidity: int,
        messages_by_uid: dict[int, bytes],
        wire_log: list[str],
    ) -> None:
        self._uidvalidity = uidvalidity
        self._messages_by_uid = dict(messages_by_uid)
        self._wire_log = wire_log
        self._rx_buffer = bytearray()
        self._pending_lines: deque[bytes] = deque([b"* OK Fake IMAP4rev1 Service Ready\r\n"])
        super().__init__(host, port)

    def open(self, host: str = "", port: int = 143, timeout: float | None = None) -> None:
        self.host = host
        self.port = port

    def send(self, data: bytes) -> None:
        raw_line = data.decode("utf-8", errors="replace").strip()
        self._wire_log.append(raw_line)
        self._handle_wire_command(raw_line)

    def _enqueue(self, *lines: bytes) -> None:
        for line in lines:
            self._pending_lines.append(line)

    def _fill_buffer(self) -> None:
        if not self._rx_buffer and self._pending_lines:
            self._rx_buffer.extend(self._pending_lines.popleft())

    def readline(self) -> bytes:
        while True:
            nl = self._rx_buffer.find(b"\n")
            if nl != -1:
                out = bytes(self._rx_buffer[: nl + 1])
                del self._rx_buffer[: nl + 1]
                return out
            if not self._pending_lines:
                return b""
            self._rx_buffer.extend(self._pending_lines.popleft())

    def read(self, size: int) -> bytes:
        while len(self._rx_buffer) < size and self._pending_lines:
            self._rx_buffer.extend(self._pending_lines.popleft())
        out = bytes(self._rx_buffer[:size])
        del self._rx_buffer[:size]
        return out

    def shutdown(self) -> None:
        self._pending_lines.clear()
        self._rx_buffer.clear()

    def _handle_wire_command(self, line: str) -> None:
        parts = line.split(" ", 2)
        tag = parts[0]
        cmd = parts[1].upper() if len(parts) > 1 else ""
        rest = parts[2] if len(parts) > 2 else ""

        if cmd == "CAPABILITY":
            self._enqueue(
                b"* CAPABILITY IMAP4rev1 UIDPLUS\r\n",
                f"{tag} OK CAPABILITY completed\r\n".encode(),
            )
            return

        if cmd == "LOGIN":
            self._enqueue(f"{tag} OK LOGIN completed\r\n".encode())
            return

        if cmd == "EXAMINE":
            count = len(self._messages_by_uid)
            self._enqueue(
                f"* {count} EXISTS\r\n".encode(),
                f"* OK [UIDVALIDITY {self._uidvalidity}] UIDs valid\r\n".encode(),
                f"{tag} OK [READ-ONLY] EXAMINE completed\r\n".encode(),
            )
            return

        if cmd == "UID":
            uid_parts = rest.split(" ", 1)
            subcmd = uid_parts[0].upper()
            subargs = uid_parts[1] if len(uid_parts) > 1 else ""
            if subcmd == "SEARCH":
                all_uids = sorted(self._messages_by_uid)
                match_range = re.search(r"UID\s+(\d+):\*", subargs, re.IGNORECASE)
                if match_range and all_uids:
                    floor_uid = int(match_range.group(1))
                    # Simula comportamento RFC 3501: sempre retorna ao menos o maior UID
                    matched = [u for u in all_uids if u >= floor_uid] or [all_uids[-1]]
                else:
                    matched = all_uids
                uid_list = " ".join(str(u) for u in matched)
                self._enqueue(
                    f"* SEARCH {uid_list}\r\n".encode(),
                    f"{tag} OK UID SEARCH completed\r\n".encode(),
                )
                return

            if subcmd == "FETCH":
                uid_str = subargs.split(" ", 1)[0]
                uid = int(uid_str)
                payload = self._messages_by_uid[uid]
                self._enqueue(
                    f"* 1 FETCH (UID {uid} BODY[] {{{len(payload)}}}\r\n".encode()
                    + payload
                    + b")\r\n",
                    f"{tag} OK UID FETCH completed\r\n".encode(),
                )
                return

        if cmd == "LOGOUT":
            self._enqueue(
                b"* BYE IMAP4rev1 Server logging out\r\n",
                f"{tag} OK LOGOUT completed\r\n".encode(),
            )
            return

        self._enqueue(f"{tag} BAD Unsupported command {cmd}\r\n".encode())


def _build_simple_rfc5322(
    *,
    message_id: str,
    sender: str = "no-reply@greenhouse.io",
    subject: str = "Application received",
    body: str = "Thanks for applying.",
    date: str = "Thu, 24 Dec 2026 10:00:00 +0000",
    in_reply_to: str | None = None,
    references: str | None = None,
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
    msg.set_content(body)
    return msg.as_bytes()


def test_imap_wire_capture_proves_zero_mutating_commands() -> None:
    wire_log: list[str] = []
    messages = {
        10: _build_simple_rfc5322(message_id="<m10@acme.com>", subject="Stage 1"),
        20: _build_simple_rfc5322(message_id="<m20@acme.com>", subject="Stage 2"),
        30: _build_simple_rfc5322(message_id="<m30@acme.com>", subject="Stage 3"),
    }
    state = {"uidvalidity": 777}

    def factory(host: str, port: int) -> WireCapturingIMAP4:
        return WireCapturingIMAP4(
            host,
            port,
            uidvalidity=state["uidvalidity"],
            messages_by_uid=messages,
            wire_log=wire_log,
        )

    fixed_clock = lambda: datetime(2026, 12, 24, 12, 0, 0, tzinfo=UTC)  # noqa: E731

    with IMAPEmailClient(
        "imap.example.com",
        "dev@example.com",
        "app-secret",
        imap_factory=factory,
        clock=fixed_clock,
    ) as client:
        # 1) Primeira sincronização sem cursor -> fallback SINCE 24-Nov-2026 com limit=2
        batch1 = client.fetch_folder("INBOX", since_days=30, limit=2)
        assert batch1.uidvalidity == 777
        assert batch1.highest_uid == 20
        assert [m.uid for m in batch1.messages] == [10, 20]

        # 2) Sincronização incremental no mesmo UIDVALIDITY -> busca apenas UID > 20
        batch2 = client.fetch_folder("INBOX", uidvalidity=777, last_uid=20, since_days=30)
        assert batch2.highest_uid == 30
        assert [m.uid for m in batch2.messages] == [30]

        # 3) Incremental quando já está no maior UID (RFC 3501 retorna 30, cliente filtra > 30)
        batch3 = client.fetch_folder("INBOX", uidvalidity=777, last_uid=30, since_days=30)
        assert batch3.messages == ()
        assert batch3.highest_uid == 30

    # Verifica mudança de UIDVALIDITY -> volta para SINCE
    state["uidvalidity"] = 888
    with IMAPEmailClient(
        "imap.example.com",
        "dev@example.com",
        "app-secret",
        imap_factory=factory,
        clock=fixed_clock,
    ) as client:
        batch4 = client.fetch_folder("INBOX", uidvalidity=777, last_uid=30, since_days=30)
        assert batch4.uidvalidity == 888
        assert [m.uid for m in batch4.messages] == [10, 20, 30]

    # Auditoria estrita no fio capturado
    assert wire_log, "Nenhum comando IMAP foi capturado no fio."
    commands = [line.split(" ", 2)[1].upper() for line in wire_log if len(line.split(" ")) >= 2]
    uid_subcommands = [
        line.split(" ", 3)[2].upper()
        for line in wire_log
        if len(line.split(" ")) >= 3 and line.split(" ", 2)[1].upper() == "UID"
    ]

    assert "EXAMINE" in commands, "Esperava EXAMINE (SELECT readonly=True) no fio IMAP."
    assert any("SINCE 24-Nov-2026" in line for line in wire_log)
    assert any("UID 21:*" in line for line in wire_log)
    assert any("BODY.PEEK[]" in line for line in wire_log)
    assert not any(
        "FETCH" in line and "BODY.PEEK[]" not in line for line in wire_log
    ), f"FETCH sem BODY.PEEK[] detectado: {wire_log}"

    for cmd in commands:
        assert cmd not in _FORBIDDEN_IMAP_COMMANDS, f"Comando IMAP mutante proibido no fio: {cmd}"
    for sub in uid_subcommands:
        assert sub not in _FORBIDDEN_IMAP_COMMANDS, f"Subcomando UID mutante proibido: {sub}"


def test_parse_rfc5322_headers_ics_html_fallback_and_quote_stripping() -> None:
    msg = EmailMessage()
    msg["Message-ID"] = "<interview-2@greenhouse.io>"
    msg["In-Reply-To"] = "<app-1@greenhouse.io>"
    msg["References"] = "<app-1@greenhouse.io>"
    msg["From"] = "Acme Recruiting <no-reply@greenhouse.io>"
    msg["To"] = "candidate@example.com"
    msg["Subject"] = "Interview Invitation - Senior Backend Engineer"
    msg["Date"] = "Thu, 24 Dec 2026 14:30:00 -0300"
    msg["Return-Path"] = "<bounces+123@greenhouse-mail.io>"
    msg["DKIM-Signature"] = (
        "v=1; a=rsa-sha256; c=relaxed/relaxed; d=Greenhouse.IO; s=s1; bh=abc; b=xyz"
    )
    msg["Auto-Submitted"] = "auto-generated"
    msg["List-Unsubscribe"] = "<mailto:unsub@greenhouse.io>"

    msg.set_content(
        "Hello!\n\n"
        "We would love to invite you for a technical interview on 2026-12-28.\n\n"
        "On Wed, Dec 23, 2026 at 10:00 AM Candidate wrote:\n"
        "> Thanks for the update!\n"
        "> Looking forward to speaking.\n"
    )

    ics_payload = (
        "BEGIN:VCALENDAR\r\n"
        "VERSION:2.0\r\n"
        "METHOD:REQUEST\r\n"
        "BEGIN:VEVENT\r\n"
        "UID:evt-42@acme.com\r\n"
        "SUMMARY:Technical Interview - Senior\r\n"
        " Backend Engineer\r\n"
        "DTSTART;TZID=America/Sao_Paulo:20261228T150000\r\n"
        "DTEND;TZID=America/Sao_Paulo:20261228T160000\r\n"
        "ORGANIZER;CN=Maria Recruiter:mailto:maria@acme.com\r\n"
        "STATUS:CONFIRMED\r\n"
        "END:VEVENT\r\n"
        "END:VCALENDAR\r\n"
    )
    msg.add_attachment(
        ics_payload.encode("utf-8"),
        maintype="text",
        subtype="calendar",
        filename="invite.ics",
    )

    envelope = parse_raw_email(msg.as_bytes(), uid=55, folder="INBOX")
    assert envelope.message_id == "<interview-2@greenhouse.io>"
    assert envelope.in_reply_to == "<app-1@greenhouse.io>"
    assert envelope.references == ["<app-1@greenhouse.io>"]
    assert envelope.thread_root_id == "<app-1@greenhouse.io>"
    assert envelope.sender == "no-reply@greenhouse.io"
    assert envelope.sender_name == "Acme Recruiting"
    assert envelope.dkim_domain == "greenhouse.io"
    assert envelope.return_path == "<bounces+123@greenhouse-mail.io>"
    assert envelope.auto_submitted == "auto-generated"
    assert envelope.list_unsubscribe == "<mailto:unsub@greenhouse.io>"
    assert envelope.received_at == "2026-12-24T17:30:00+00:00"
    assert "technical interview on 2026-12-28" in envelope.body_sanitized
    assert "Thanks for the update!" not in envelope.body_sanitized

    assert len(envelope.calendar_invites) == 1
    invite = envelope.calendar_invites[0]
    assert invite.method == "REQUEST"
    assert invite.summary == "Technical Interview - SeniorBackend Engineer"
    assert invite.dtstart == "20261228T150000"
    assert invite.organizer == "maria@acme.com"
    assert invite.status == "CONFIRMED"
    assert invite.uid == "evt-42@acme.com"

    # Fallback HTML sem <script> e <style>
    html_msg = EmailMessage()
    html_msg["Message-ID"] = "<html-only@acme.com>"
    html_msg["From"] = "recruiting@acme.com"
    html_msg["Subject"] = "Next steps"
    html_msg["Date"] = "Thu, 24 Dec 2026 15:00:00 +0000"
    html_msg.add_alternative(
        "<html><head><style>.x{color:red}</style></head>"
        "<body><script>alert('xss')</script><p>Welcome to the <b>assessment</b> stage.</p></body>"
        "</html>",
        subtype="html",
    )
    html_env = parse_raw_email(html_msg.as_bytes())
    assert "Welcome to the assessment stage." in html_env.body_sanitized
    assert "alert('xss')" not in html_env.body_sanitized
    assert "color:red" not in html_env.body_sanitized

    # Parser `.ics` direto com método CANCEL sem VEVENT
    cancel_invites = parse_ics_calendar("BEGIN:VCALENDAR\nMETHOD:CANCEL\nEND:VCALENDAR\n")
    assert len(cancel_invites) == 1
    assert cancel_invites[0].method == "CANCEL"


def test_scrub_pii_and_envelope_zero_pii_leakage() -> None:
    raw_secrets = [
        "123.456.789-01",
        "98765432100",
        "12.345.678/0001-99",
        "12.345.678-9",
        "123-45-6789",
        "+55 (11) 98765-4321",
        "(21) 3456-7890",
        "11 91234-5678",
        "+1-415-555-0199",
        "tel:+5511999998888",
        "superSecretToken999",
        "hmacSigValue888",
        "oauthCode777",
        "authSecret666",
        "fragToken555",
        "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.signatureValueABC123",
        "bearerSecretValueXYZ123",
        "849201",
    ]

    body = (
        "Hi candidate, your technical interview at Acme is on 2026-12-28.\n"
        "Salary band: R$ 25.000 - R$ 30.000.\n"
        "CPF: 123.456.789-01 | CPF 98765432100 | CNPJ 12.345.678/0001-99\n"
        "RG: 12.345.678-9 | SSN 123-45-6789\n"
        "Phones: +55 (11) 98765-4321, (21) 3456-7890, 11 91234-5678, +1-415-555-0199\n"
        "Call tel:+5511999998888\n"
        "Portal: https://ats.acme.com/review?utm_source=ats&token=superSecretToken999"
        "&sig=hmacSigValue888&code=oauthCode777&auth=authSecret666#access_token=fragToken555\n"
        "JWT: eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.signatureValueABC123\n"
        "Header: Bearer bearerSecretValueXYZ123\n"
        "Verification code: 849201\n"
    )

    msg = EmailMessage()
    msg["Message-ID"] = "<pii-check@acme.com>"
    msg["From"] = "recruiter@acme.com"
    msg["Subject"] = "Interview call +55 (11) 98765-4321"
    msg["Date"] = "Thu, 24 Dec 2026 16:00:00 +0000"
    msg.set_content(body)
    msg.add_attachment(
        (
            b"BEGIN:VCALENDAR\r\nMETHOD:REQUEST\r\nBEGIN:VEVENT\r\n"
            b"SUMMARY:Call on +55 (11) 98765-4321\r\n"
            b"DTSTART:20261228T150000Z\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n"
        ),
        maintype="text",
        subtype="calendar",
        filename="call.ics",
    )

    envelope = parse_raw_email(msg.as_bytes())
    serialized = envelope.model_dump_json()

    for secret in raw_secrets:
        assert secret not in envelope.body_sanitized, f"PII vazou em body_sanitized: {secret}"
        assert secret not in envelope.subject, f"PII vazou em subject: {secret}"
        assert secret not in serialized, f"PII vazou no envelope serializado: {secret}"

    # Fatos não-sensíveis permanecem intactos para classificação e extração
    assert "2026-12-28" in envelope.body_sanitized
    assert "R$ 25.000 - R$ 30.000" in envelope.body_sanitized
    assert "utm_source=ats" in envelope.body_sanitized
    assert "token=REDACTED" in envelope.body_sanitized
    assert "sig=REDACTED" in envelope.body_sanitized
    assert "code=REDACTED" in envelope.body_sanitized
    assert "auth=REDACTED" in envelope.body_sanitized
    assert "[REDACTED_CPF]" in scrub_pii("CPF: 123.456.789-01")


def test_thread_graph_resolution_via_headers_and_database(tmp_path: Path) -> None:
    repo = JobRepository(tmp_path / "threads.db")

    # Ingestão fora de ordem: reply2 -> root -> reply3 (apenas In-Reply-To: reply2, sem References)
    raw_reply2 = _build_simple_rfc5322(
        message_id="<reply-2@acme.com>",
        in_reply_to="<reply-1@acme.com>",
        references="<root@acme.com> <reply-1@acme.com>",
        date="Thu, 24 Dec 2026 12:00:00 +0000",
    )
    env_reply2 = parse_raw_email(raw_reply2, repo=repo)
    assert env_reply2.thread_root_id == "<root@acme.com>"
    repo.append_email_message(env_reply2)

    raw_root = _build_simple_rfc5322(
        message_id="<root@acme.com>",
        date="Thu, 24 Dec 2026 10:00:00 +0000",
    )
    env_root = parse_raw_email(raw_root, repo=repo)
    assert env_root.thread_root_id == "<root@acme.com>"
    repo.append_email_message(env_root)

    # reply3 referencia apenas <reply-2@acme.com> sem listar <root@acme.com>; resolve via DB!
    resolved_from_db = resolve_thread_root_id(
        "<reply-3@acme.com>",
        in_reply_to="<reply-2@acme.com>",
        references=[],
        repo=repo,
    )
    assert resolved_from_db == "<root@acme.com>"


def test_deterministic_bulk_noise_filter() -> None:
    cfg = EmailConfig()

    # 1. Alerta do LinkedIn com List-Unsubscribe -> bloqueado
    linkedin_msg = EmailMessage()
    linkedin_msg["Message-ID"] = "<li-alert-1@linkedin.com>"
    linkedin_msg["From"] = "LinkedIn Job Alerts <jobalerts-noreply@linkedin.com>"
    linkedin_msg["Subject"] = "30+ new jobs for you: Senior Python Engineer"
    linkedin_msg["Date"] = "Thu, 24 Dec 2026 09:00:00 +0000"
    linkedin_msg["List-Unsubscribe"] = "<https://www.linkedin.com/e/v2?unsubscribe=1>"
    linkedin_msg.set_content("Check out these jobs.")
    li_env = parse_raw_email(linkedin_msg.as_bytes())
    assert li_env.is_bulk_list is True
    assert is_bulk_noise(li_env, cfg) is True
    assert detect_bulk_noise(li_env, cfg) is not None

    # 2. Newsletter / digest genérico com List-Unsubscribe -> bloqueado
    newsletter_msg = EmailMessage()
    newsletter_msg["Message-ID"] = "<news-1@techweekly.io>"
    newsletter_msg["From"] = "Tech Weekly <digest@techweekly.io>"
    newsletter_msg["Subject"] = "Weekly digest: top engineering reads"
    newsletter_msg["Date"] = "Thu, 24 Dec 2026 09:30:00 +0000"
    newsletter_msg["List-Unsubscribe"] = "<mailto:unsub@techweekly.io>"
    newsletter_msg.set_content("Read this week's articles.")
    news_env = parse_raw_email(newsletter_msg.as_bytes())
    assert is_bulk_noise(news_env, cfg) is True

    # 3. E-mail legítimo de ATS (Greenhouse) mesmo com List-Unsubscribe -> NÃO bloqueado
    ats_msg = EmailMessage()
    ats_msg["Message-ID"] = "<gh-1@greenhouse.io>"
    ats_msg["From"] = "Acme <no-reply@greenhouse.io>"
    ats_msg["Subject"] = "Update on your application for Backend Engineer"
    ats_msg["Date"] = "Thu, 24 Dec 2026 10:00:00 +0000"
    ats_msg["DKIM-Signature"] = "v=1; d=greenhouse.io; s=s1"
    ats_msg["List-Unsubscribe"] = "<mailto:unsub@greenhouse.io>"
    ats_msg.set_content("Unfortunately we decided not to move forward.")
    ats_env = parse_raw_email(ats_msg.as_bytes())
    assert is_bulk_noise(ats_env, cfg) is False

    # 4. E-mail com convite .ics -> NUNCA bloqueado pelo filtro de ruído em massa
    ics_msg = EmailMessage()
    ics_msg["Message-ID"] = "<ics-1@startup.io>"
    ics_msg["From"] = "newsletter@startup.io"
    ics_msg["Subject"] = "Interview Invite"
    ics_msg["Date"] = "Thu, 24 Dec 2026 11:00:00 +0000"
    ics_msg["List-Unsubscribe"] = "<mailto:unsub@startup.io>"
    ics_msg.set_content("See attached invite.")
    ics_msg.add_attachment(
        b"BEGIN:VCALENDAR\r\nMETHOD:REQUEST\r\nBEGIN:VEVENT\r\nSUMMARY:Interview\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n",
        maintype="text",
        subtype="calendar",
        filename="invite.ics",
    )
    ics_env = parse_raw_email(ics_msg.as_bytes())
    assert is_bulk_noise(ics_env, cfg) is False


def test_imap_client_validates_arguments() -> None:
    with pytest.raises(ValueError, match="host"):
        IMAPEmailClient("   ", "user@example.com", "pw")
    with pytest.raises(ValueError, match="Credenciais"):
        IMAPEmailClient("imap.example.com", "", "pw")
