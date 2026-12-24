"""Ingestão IMAP estritamente read-only, parser RFC 5322/.ics, scrubber PII e threading."""

from __future__ import annotations

import email.policy
import hashlib
import imaplib
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from email.message import EmailMessage
from email.parser import BytesParser
from email.utils import parseaddr, parsedate_to_datetime
from html.parser import HTMLParser
from typing import Any, Protocol
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from ff_jobs.config import EmailConfig
from ff_jobs.db import JobRepository
from ff_jobs.schemas import CalendarInvite, RawEmailEnvelope

_IMAP_MONTHS = (
    "Jan",
    "Feb",
    "Mar",
    "Apr",
    "May",
    "Jun",
    "Jul",
    "Aug",
    "Sep",
    "Oct",
    "Nov",
    "Dec",
)

_MAX_BODY_CHARS = 16_000

_MSG_ID_RE = re.compile(r"<[^<>\s]+>")
_DKIM_DOMAIN_RE = re.compile(r"(?:^|;)\s*d\s*=\s*([a-zA-Z0-9.-]+)", re.IGNORECASE)

# Padrões de PII para sanitização obrigatória antes de persistência e chamadas LLM
_URL_RE = re.compile(r"https?://[^\s<>\"'()]+", re.IGNORECASE)
_SENSITIVE_PARAM_EXACT = frozenset(
    {
        "token",
        "sig",
        "signature",
        "code",
        "auth",
        "key",
        "apikey",
        "api_key",
        "secret",
        "password",
        "passwd",
        "pwd",
        "session",
        "session_id",
        "sid",
        "jwt",
        "nonce",
        "state",
        "otp",
        "verify",
        "magic",
        "hmac",
        "credential",
        "oauth",
        "access_token",
        "id_token",
        "refresh_token",
        "auth_token",
        "x-amz-signature",
        "x-amz-credential",
        "x-amz-security-token",
    }
)
_SENSITIVE_PARAM_SUFFIXES = (
    "_token",
    "-token",
    "_sig",
    "-sig",
    "_signature",
    "-signature",
    "_code",
    "-code",
    "_auth",
    "-auth",
    "_secret",
    "-secret",
    "_key",
    "-key",
)
_JWT_RE = re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b")
_BEARER_RE = re.compile(r"\b(Bearer)\s+[A-Za-z0-9._~+/=-]{12,}", re.IGNORECASE)

# Documentos brasileiros (CPF, CNPJ, RG rotulado) e SSN
_CPF_FORMATTED_RE = re.compile(r"(?<!\d)\d{3}\.\d{3}\.\d{3}-\d{2}(?!\d)")
_CPF_LABELED_RE = re.compile(
    r"(\bCPF\b\s*[:#-]?\s*)(\d{3}\.?\d{3}\.?\d{3}-?\d{2})(?!\d)",
    re.IGNORECASE,
)
_CNPJ_FORMATTED_RE = re.compile(r"(?<!\d)\d{2}\.\d{3}\.\d{3}/\d{4}-\d{2}(?!\d)")
_RG_LABELED_RE = re.compile(
    r"(\bRG\b\s*[:#-]?\s*)(\d{1,2}\.?\d{3}\.?\d{3}-?[0-9Xx])(?![0-9A-Za-z])",
    re.IGNORECASE,
)
_SSN_RE = re.compile(r"(?<!\d)\d{3}-\d{2}-\d{4}(?!\d)")

# Telefones (BR e internacionais), evitando colisão com datas ISO (YYYY-MM-DD) e salários
_TEL_URI_RE = re.compile(r"\btel:\+?[\d().\-\s]{7,20}\d", re.IGNORECASE)
_PHONE_INTL_RE = re.compile(
    r"(?<!\w)\+\d{1,3}[\s.-]?(?:\(\d{1,4}\)[\s.-]?)?(?:\d[\s.-]?){7,12}\d(?!\d)"
)
_PHONE_PAREN_RE = re.compile(
    r"(?<!\w)\(\d{2,3}\)\s*\d{4,5}[\s.-]?\d{4}(?!\d)"
)
_PHONE_BR_CELL_RE = re.compile(
    r"(?<!\d)(?<!-)\b\d{2}\s+9\d{4}[\s.-]?\d{4}\b(?!\d)"
)
_PHONE_US_DASH_RE = re.compile(
    r"(?<!\d)(?<!-)\b[2-9]\d{2}[.-]\d{3}[.-]\d{4}\b(?!\d)"
)
_PHONE_LABELED_RE = re.compile(
    r"(\b(?:telefone|celular|whatsapp|phone|mobile|tel|fone)\b\s*[:#-]?\s*)"
    r"(\+?[\d().\-\s]{8,20}\d)",
    re.IGNORECASE,
)

# Códigos OTP/verificação rotulados (mantém rótulo para detecção de ruído, mascara dígitos)
_OTP_LABELED_RE = re.compile(
    r"(\b(?:verification\s+code|security\s+code|passcode|otp|"
    r"c[óo]digo\s+de\s+(?:verifica[çc][ãa]o|seguran[çc]a|acesso))\b"
    r"(?:\s+(?:is|[ée]))?\s*[:#-]?\s*)"
    r"(\d{4,8})\b",
    re.IGNORECASE,
)

# Marcadores de início de citação / histórico de resposta
_QUOTE_HEADER_RES = (
    re.compile(r"^\s*On\s+.+wrote:\s*$", re.IGNORECASE),
    re.compile(r"^\s*Em\s+.+escreveu:\s*$", re.IGNORECASE),
    re.compile(
        r"^\s*-{2,}\s*(?:Original Message|Mensagem original|Forwarded message)\s*-{2,}\s*$",
        re.IGNORECASE,
    ),
    re.compile(r"^\s*_{10,}\s*$"),
    re.compile(r"^\s*From:\s+.+$", re.IGNORECASE),
)

_BULK_LOCAL_HINTS = (
    "digest",
    "newsletter",
    "newsletters",
    "jobalert",
    "jobalerts",
    "jobs-listings",
    "marketing",
    "promo",
    "promotions",
    "campaign",
    "notifications-noreply",
)
_BULK_SUBJECT_HINTS = (
    "new jobs for you",
    "jobs you might be interested in",
    "job alert",
    "jobs matching your",
    "vagas recomendadas",
    "novas vagas para",
    "alerta de vagas",
    "weekly digest",
    "daily digest",
    "top jobs this week",
    "melhores vagas da semana",
)


def _utc_now() -> datetime:
    return datetime.now(UTC)


class EmailClientError(Exception):
    """Erro base da camada de ingestão de e-mails."""


class EmailConnectionError(EmailClientError):
    """Erro de conexão ou protocolo IMAP."""


@dataclass(frozen=True, slots=True)
class FetchedRawEmail:
    """Mensagem RFC 5322 bruta retornada por um `EmailProvider`."""

    uid: int | None
    folder: str
    raw_bytes: bytes


@dataclass(frozen=True, slots=True)
class FolderFetchBatch:
    """Lote incremental obtido de uma pasta de e-mail."""

    folder: str
    uidvalidity: int | None
    highest_uid: int
    messages: tuple[FetchedRawEmail, ...]


class EmailProvider(Protocol):
    """Protocolo de leitura de e-mails retornando bytes brutos RFC 5322."""

    def fetch_folder(
        self,
        folder: str,
        *,
        uidvalidity: int | None = None,
        last_uid: int = 0,
        since_days: int = 30,
        limit: int | None = None,
    ) -> FolderFetchBatch:
        """Retorna mensagens brutas RFC 5322 da pasta `folder` em modo somente leitura."""
        ...

    def close(self) -> None:
        """Encerra a sessão de leitura de forma segura."""
        ...


def _format_imap_date(dt: datetime) -> str:
    """Formata data em `DD-Mon-YYYY` independente do locale do sistema operacional."""
    month = _IMAP_MONTHS[dt.month - 1]
    return f"{dt.day:02d}-{month}-{dt.year:04d}"


def _parse_uidvalidity(conn: Any) -> int | None:
    """Extrai `UIDVALIDITY` inteiro da resposta do `EXAMINE` (`SELECT readonly=True`)."""
    try:
        _, values = conn.response("UIDVALIDITY")
    except Exception:
        return None
    if not values:
        return None
    for val in values:
        if val is None:
            continue
        text = (
            val.decode("ascii", errors="ignore")
            if isinstance(val, (bytes, bytearray))
            else str(val)
        )
        match = re.search(r"\d+", text)
        if match:
            return int(match.group(0))
    return None


def _extract_raw_bytes_from_fetch(fetch_data: Sequence[Any]) -> bytes | None:
    for item in fetch_data:
        if isinstance(item, tuple) and len(item) >= 2 and isinstance(item[1], (bytes, bytearray)):
            return bytes(item[1])
    return None


class IMAPEmailClient:
    """Conector IMAP4_SSL estritamente read-only (`SELECT readonly=True` + `BODY.PEEK[]`).

    Invariante de segurança: nunca emite `STORE`, `EXPUNGE`, `MOVE`, `COPY` ou `DELETE`,
    nem modifica a flag `\\Seen` das mensagens na caixa de entrada.
    """

    def __init__(
        self,
        host: str,
        user: str,
        password: str,
        *,
        port: int = 993,
        imap_factory: Callable[[str, int], Any] = imaplib.IMAP4_SSL,
        clock: Callable[[], datetime] = _utc_now,
    ) -> None:
        clean_host = host.strip()
        clean_user = user.strip()
        if not clean_host:
            raise ValueError("O parâmetro 'host' IMAP não pode ser vazio.")
        if not clean_user or not password:
            raise ValueError("Credenciais IMAP ('user' e 'password') são obrigatórias.")
        self._host = clean_host
        self._port = int(port)
        self._user = clean_user
        self._password = password
        self._imap_factory = imap_factory
        self._clock = clock
        self._conn: Any | None = None

    def __enter__(self) -> IMAPEmailClient:
        self._ensure_connected()
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        self.close()

    def _ensure_connected(self) -> Any:
        if self._conn is not None:
            return self._conn
        try:
            conn = self._imap_factory(self._host, self._port)
            status, _ = conn.login(self._user, self._password)
            if status != "OK":
                raise EmailConnectionError(
                    f"Falha de autenticação IMAP em {self._host}:{self._port}"
                )
            self._conn = conn
            return conn
        except EmailConnectionError:
            raise
        except Exception as exc:
            raise EmailConnectionError(
                f"Erro ao conectar/autenticar no servidor IMAP {self._host}:{self._port}: {exc}"
            ) from exc

    def close(self) -> None:
        """Encerra a conexão IMAP via `LOGOUT` sem emitir `CLOSE`/`EXPUNGE`."""
        conn = self._conn
        self._conn = None
        if conn is not None:
            try:
                conn.logout()
            except Exception:
                pass

    def fetch_folder(
        self,
        folder: str,
        *,
        uidvalidity: int | None = None,
        last_uid: int = 0,
        since_days: int = 30,
        limit: int | None = None,
    ) -> FolderFetchBatch:
        """Busca mensagens novas com `readonly=True` e cursor `(UIDVALIDITY, last_uid)`."""
        clean_folder = folder.strip()
        if not clean_folder:
            raise ValueError("O parâmetro 'folder' não pode ser vazio.")
        if since_days < 1:
            raise ValueError("O parâmetro 'since_days' deve ser >= 1.")
        if limit is not None and limit < 0:
            raise ValueError("O parâmetro 'limit' deve ser >= 0.")

        conn = self._ensure_connected()
        # Invariante absoluto: SELECT sempre com readonly=True (emite EXAMINE no fio IMAP)
        sel_status, _ = conn.select(clean_folder, readonly=True)
        if sel_status != "OK":
            raise EmailConnectionError(
                f"Não foi possível abrir pasta IMAP read-only: {clean_folder!r}"
            )

        server_uidvalidity = _parse_uidvalidity(conn)
        use_incremental = (
            uidvalidity is not None
            and server_uidvalidity is not None
            and uidvalidity == server_uidvalidity
            and last_uid > 0
        )

        if limit == 0:
            base_uid = last_uid if use_incremental else 0
            return FolderFetchBatch(
                folder=clean_folder,
                uidvalidity=server_uidvalidity,
                highest_uid=base_uid,
                messages=(),
            )

        if use_incremental:
            search_status, search_data = conn.uid("SEARCH", None, "UID", f"{last_uid + 1}:*")
        else:
            cutoff_dt = self._clock() - timedelta(days=since_days)
            since_str = _format_imap_date(cutoff_dt)
            search_status, search_data = conn.uid("SEARCH", None, "SINCE", since_str)

        if search_status != "OK":
            raise EmailConnectionError(
                f"Falha ao executar UID SEARCH em {clean_folder!r}: status={search_status!r}"
            )

        raw_uid_tokens: list[str] = []
        for entry in search_data or []:
            if not entry:
                continue
            decoded = (
                entry.decode("ascii", errors="ignore")
                if isinstance(entry, (bytes, bytearray))
                else str(entry)
            )
            raw_uid_tokens.extend(decoded.split())

        candidate_uids = sorted({int(tok) for tok in raw_uid_tokens if tok.isdigit()})
        if use_incremental:
            # RFC 3501: `UID <N>:*` pode retornar o maior UID existente mesmo quando <= last_uid
            candidate_uids = [uid for uid in candidate_uids if uid > last_uid]

        if limit is not None:
            candidate_uids = candidate_uids[:limit]

        fetched: list[FetchedRawEmail] = []
        highest_uid = last_uid if use_incremental else 0

        for uid in candidate_uids:
            # BODY.PEEK[] garante que nem a flag \Seen seja mutada no servidor
            fetch_status, fetch_data = conn.uid("FETCH", str(uid), "(BODY.PEEK[])")
            if fetch_status != "OK" or not fetch_data:
                continue
            raw_bytes = _extract_raw_bytes_from_fetch(fetch_data)
            if raw_bytes is None:
                continue
            fetched.append(FetchedRawEmail(uid=uid, folder=clean_folder, raw_bytes=raw_bytes))
            if uid > highest_uid:
                highest_uid = uid

        return FolderFetchBatch(
            folder=clean_folder,
            uidvalidity=server_uidvalidity,
            highest_uid=highest_uid,
            messages=tuple(fetched),
        )


# ---------------------------------------------------------------------------
# Normalização de HTML, remoção de citações e PII Scrubber
# ---------------------------------------------------------------------------


class _SafeHTMLTextExtractor(HTMLParser):
    """Extrai texto visível de HTML descartando `<script>`, `<style>` e `<noscript>`."""

    _SKIP_TAGS = frozenset({"script", "style", "noscript", "head", "title"})
    _BLOCK_TAGS = frozenset(
        {"p", "div", "br", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6", "section", "article"}
    )

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._skip_depth = 0
        self._parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        lowered = tag.lower()
        if lowered in self._SKIP_TAGS:
            self._skip_depth += 1
        elif self._skip_depth == 0 and lowered in self._BLOCK_TAGS:
            self._parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        lowered = tag.lower()
        if lowered in self._SKIP_TAGS:
            if self._skip_depth > 0:
                self._skip_depth -= 1
        elif self._skip_depth == 0 and lowered in self._BLOCK_TAGS:
            self._parts.append("\n")

    def handle_data(self, data: str) -> None:
        if self._skip_depth == 0 and data:
            self._parts.append(data)

    def get_text(self) -> str:
        return "".join(self._parts)


def html_to_plain_text(html_content: str) -> str:
    """Converte HTML em texto plano descartando scripts, estilos e tags."""
    extractor = _SafeHTMLTextExtractor()
    extractor.feed(html_content)
    extractor.close()
    return extractor.get_text()


def strip_quoted_replies(text: str) -> str:
    """Remove blocos de citações longas e históricos de respostas encadeadas."""
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    lines = normalized.split("\n")
    kept: list[str] = []
    idx = 0
    total = len(lines)

    while idx < total:
        line = lines[idx]
        stripped = line.strip()

        # Detecta cabeçalho clássico de histórico citado (`On ... wrote:`, `Em ... escreveu:`, etc.)
        if any(pattern.match(line) for pattern in _QUOTE_HEADER_RES):
            if stripped.lower().startswith("from:"):
                # Só corta bloco Outlook (`From:` + `Sent:`/`Enviado:`/`To:` nas próximas 4 linhas)
                lookahead = "\n".join(lines[idx + 1 : idx + 5]).lower()
                if any(
                    marker in lookahead
                    for marker in ("sent:", "date:", "to:", "enviado:", "para:")
                ):
                    break
            else:
                break

        # Detecta bloco de linhas citadas com `>` (remove blocos com >= 2 linhas citadas)
        if stripped.startswith(">"):
            end_quote = idx
            while end_quote < total and (
                lines[end_quote].strip().startswith(">") or not lines[end_quote].strip()
            ):
                end_quote += 1
            quoted_non_empty = sum(1 for ln in lines[idx:end_quote] if ln.strip().startswith(">"))
            if quoted_non_empty >= 2:
                idx = end_quote
                continue

        kept.append(line.rstrip())
        idx += 1

    collapsed = "\n".join(kept)
    collapsed = re.sub(r"[ \t]{2,}", " ", collapsed)
    collapsed = re.sub(r"\n{3,}", "\n\n", collapsed)
    return collapsed.strip()


def _is_sensitive_param_name(name: str) -> bool:
    lowered = name.strip().lower()
    if lowered in _SENSITIVE_PARAM_EXACT:
        return True
    return any(lowered.endswith(suffix) for suffix in _SENSITIVE_PARAM_SUFFIXES)


def _scrub_url_match(match: re.Match[str]) -> str:
    raw_url = match.group(0)
    trailing = ""
    while raw_url and raw_url[-1] in ".,;!?)]":
        trailing = raw_url[-1] + trailing
        raw_url = raw_url[:-1]

    try:
        parts = urlsplit(raw_url)
    except ValueError:
        return raw_url + trailing

    changed = False

    new_query = parts.query
    if parts.query:
        pairs = parse_qsl(parts.query, keep_blank_values=True)
        scrubbed_pairs: list[tuple[str, str]] = []
        for k, v in pairs:
            if _is_sensitive_param_name(k):
                scrubbed_pairs.append((k, "REDACTED"))
                changed = True
            else:
                scrubbed_pairs.append((k, v))
        if changed:
            new_query = urlencode(scrubbed_pairs, doseq=True)

    new_fragment = parts.fragment
    if parts.fragment and "=" in parts.fragment:
        frag_pairs = parse_qsl(parts.fragment, keep_blank_values=True)
        frag_changed = False
        scrubbed_frag: list[tuple[str, str]] = []
        for k, v in frag_pairs:
            if _is_sensitive_param_name(k):
                scrubbed_frag.append((k, "REDACTED"))
                frag_changed = True
            else:
                scrubbed_frag.append((k, v))
        if frag_changed:
            new_fragment = urlencode(scrubbed_frag, doseq=True)
            changed = True

    if not changed:
        return raw_url + trailing

    rebuilt = urlunsplit((parts.scheme, parts.netloc, parts.path, new_query, new_fragment))
    return rebuilt + trailing


def scrub_pii(text: str) -> str:
    """Mascara PII bruto (telefones, documentos, OTPs, JWTs e querystrings sensíveis)."""
    if not text:
        return ""

    out = _URL_RE.sub(_scrub_url_match, text)
    out = _JWT_RE.sub("[REDACTED_TOKEN]", out)
    out = _BEARER_RE.sub(r"\1 [REDACTED_TOKEN]", out)

    out = _CPF_FORMATTED_RE.sub("[REDACTED_CPF]", out)
    out = _CPF_LABELED_RE.sub(r"\1[REDACTED_CPF]", out)
    out = _CNPJ_FORMATTED_RE.sub("[REDACTED_DOC]", out)
    out = _RG_LABELED_RE.sub(r"\1[REDACTED_DOC]", out)
    out = _SSN_RE.sub("[REDACTED_DOC]", out)

    out = _TEL_URI_RE.sub("tel:[REDACTED_PHONE]", out)
    out = _PHONE_LABELED_RE.sub(r"\1[REDACTED_PHONE]", out)
    out = _PHONE_INTL_RE.sub("[REDACTED_PHONE]", out)
    out = _PHONE_PAREN_RE.sub("[REDACTED_PHONE]", out)
    out = _PHONE_BR_CELL_RE.sub("[REDACTED_PHONE]", out)
    out = _PHONE_US_DASH_RE.sub("[REDACTED_PHONE]", out)

    out = _OTP_LABELED_RE.sub(r"\1[REDACTED_CODE]", out)
    return out


# ---------------------------------------------------------------------------
# Parser `.ics` (RFC 5545) e RFC 5322
# ---------------------------------------------------------------------------


def _unfold_ics_lines(ics_text: str) -> list[str]:
    normalized = ics_text.replace("\r\n", "\n").replace("\r", "\n")
    unfolded: list[str] = []
    for line in normalized.split("\n"):
        if line.startswith((" ", "\t")) and unfolded:
            unfolded[-1] += line[1:]
        else:
            unfolded.append(line)
    return unfolded


def _unescape_ics_value(value: str) -> str:
    return (
        value.replace("\\n", " ")
        .replace("\\N", " ")
        .replace("\\,", ",")
        .replace("\\;", ";")
        .replace("\\\\", "\\")
        .strip()
    )


def _normalize_ics_organizer(raw_value: str) -> str | None:
    cleaned = raw_value.strip()
    if cleaned.lower().startswith("mailto:"):
        cleaned = cleaned[7:].strip()
    return cleaned or None


def parse_ics_calendar(ics_text: str) -> list[CalendarInvite]:
    """Extrai convites (`METHOD`, `SUMMARY`, `DTSTART`, `ORGANIZER`, `STATUS`) de `.ics`."""
    if not ics_text or not ics_text.strip():
        return []

    lines = _unfold_ics_lines(ics_text)
    calendar_method: str | None = None
    invites: list[CalendarInvite] = []
    in_vevent = False
    current: dict[str, str] = {}

    for line in lines:
        stripped = line.strip()
        if not stripped:
            continue
        upper = stripped.upper()
        if upper == "BEGIN:VEVENT":
            in_vevent = True
            current = {}
            continue
        if upper == "END:VEVENT":
            in_vevent = False
            method = current.get("METHOD") or calendar_method
            summary = (
                scrub_pii(_unescape_ics_value(current["SUMMARY"]))
                if "SUMMARY" in current
                else None
            )
            organizer = (
                _normalize_ics_organizer(current["ORGANIZER"])
                if "ORGANIZER" in current
                else None
            )
            invites.append(
                CalendarInvite(
                    method=method,
                    summary=summary,
                    dtstart=current.get("DTSTART"),
                    dtend=current.get("DTEND"),
                    organizer=organizer,
                    status=current.get("STATUS"),
                    uid=current.get("UID"),
                )
            )
            current = {}
            continue

        if ":" not in stripped:
            continue
        prop_part, value_part = stripped.split(":", 1)
        prop_name = prop_part.split(";", 1)[0].strip().upper()
        value = value_part.strip()

        if not in_vevent:
            if prop_name == "METHOD" and value:
                calendar_method = value.upper()
            continue

        if prop_name in {"METHOD", "SUMMARY", "DTSTART", "DTEND", "ORGANIZER", "STATUS", "UID"}:
            current[prop_name] = value

    if not invites and calendar_method is not None:
        invites.append(CalendarInvite(method=calendar_method))

    return invites


def normalize_message_id(raw: str | None) -> str | None:
    """Normaliza um `Message-ID` RFC 5322 preservando formato canônico `<...>`."""
    if not raw:
        return None
    match = _MSG_ID_RE.search(raw)
    if match:
        return match.group(0).strip()
    cleaned = raw.strip()
    if not cleaned:
        return None
    if not (cleaned.startswith("<") and cleaned.endswith(">")):
        return f"<{cleaned}>"
    return cleaned


def extract_references(raw_header: str | None) -> list[str]:
    """Extrai todos os `Message-ID`s ordenados do cabeçalho `References`."""
    if not raw_header:
        return []
    seen: set[str] = set()
    ordered: list[str] = []
    for token in _MSG_ID_RE.findall(raw_header):
        cleaned = token.strip()
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            ordered.append(cleaned)
    return ordered


def extract_dkim_domain(msg: EmailMessage) -> str | None:
    """Extrai o domínio `d=` do cabeçalho `DKIM-Signature` (lowercase, sem ponto final)."""
    signatures = msg.get_all("DKIM-Signature", [])
    for raw_sig in signatures:
        sig_text = str(raw_sig)
        match = _DKIM_DOMAIN_RE.search(sig_text)
        if match:
            domain = match.group(1).strip().rstrip(".").lower()
            if domain:
                return domain
    return None


def _decode_part_text(part: EmailMessage) -> str:
    try:
        content = part.get_content()
        if isinstance(content, str):
            return content
        if isinstance(content, (bytes, bytearray)):
            charset = part.get_content_charset() or "utf-8"
            return bytes(content).decode(charset, errors="replace")
    except Exception:
        pass
    payload = part.get_payload(decode=True)
    if isinstance(payload, (bytes, bytearray)):
        charset = part.get_content_charset() or "utf-8"
        return bytes(payload).decode(charset, errors="replace")
    return ""


def _extract_body_and_invites(msg: EmailMessage) -> tuple[str, list[CalendarInvite]]:
    plain_parts: list[str] = []
    html_parts: list[str] = []
    invites: list[CalendarInvite] = []

    parts = list(msg.walk()) if msg.is_multipart() else [msg]
    for part in parts:
        if part.is_multipart():
            continue
        content_type = (part.get_content_type() or "").lower()
        disposition = (part.get_content_disposition() or "").lower()
        filename = (part.get_filename() or "").lower()

        if content_type in {"text/calendar", "application/ics"} or filename.endswith(".ics"):
            ics_raw = _decode_part_text(part)
            invites.extend(parse_ics_calendar(ics_raw))
            continue

        if disposition == "attachment":
            continue

        if content_type == "text/plain":
            text = _decode_part_text(part)
            if text.strip():
                plain_parts.append(text)
        elif content_type == "text/html":
            html_raw = _decode_part_text(part)
            if html_raw.strip():
                html_parts.append(html_raw)

    if plain_parts:
        raw_body = "\n\n".join(plain_parts)
    elif html_parts:
        raw_body = html_to_plain_text("\n\n".join(html_parts))
    else:
        raw_body = ""

    cleaned_body = strip_quoted_replies(raw_body)
    sanitized_body = scrub_pii(cleaned_body)
    if len(sanitized_body) > _MAX_BODY_CHARS:
        sanitized_body = sanitized_body[:_MAX_BODY_CHARS].rstrip()
    return sanitized_body, invites


def _parse_received_at(raw_date: str | None, clock: Callable[[], datetime]) -> str:
    if raw_date:
        try:
            dt = parsedate_to_datetime(raw_date)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=UTC)
            return dt.astimezone(UTC).isoformat()
        except Exception:
            pass
    return clock().astimezone(UTC).isoformat()


def resolve_thread_root_id(
    message_id: str,
    in_reply_to: str | None,
    references: Sequence[str],
    *,
    repo: JobRepository | None = None,
    known_roots: Mapping[str, str] | None = None,
) -> str:
    """Resolve `thread_root_id` via `References`/`In-Reply-To` + tabela `email_messages`.

    Garante estabilidade mesmo sob ingestão fora de ordem (ex.: resposta antes da raiz).
    """
    norm_mid = normalize_message_id(message_id) or message_id.strip()
    ancestors: list[str] = []
    seen: set[str] = set()

    for ref in references:
        norm_ref = normalize_message_id(ref)
        if norm_ref and norm_ref not in seen:
            seen.add(norm_ref)
            ancestors.append(norm_ref)

    norm_reply = normalize_message_id(in_reply_to)
    if norm_reply and norm_reply not in seen:
        seen.add(norm_reply)
        ancestors.append(norm_reply)

    lookup_chain = [norm_mid, *ancestors]

    if known_roots:
        for candidate in lookup_chain:
            if candidate in known_roots:
                return known_roots[candidate]

    if repo is not None:
        persisted_root = repo.find_thread_root_by_message_ids(lookup_chain)
        if persisted_root is not None:
            return persisted_root

    if ancestors:
        return ancestors[0]
    return norm_mid


def parse_raw_email(
    raw_bytes: bytes,
    *,
    uid: int | None = None,
    folder: str = "INBOX",
    repo: JobRepository | None = None,
    known_roots: Mapping[str, str] | None = None,
    clock: Callable[[], datetime] = _utc_now,
) -> RawEmailEnvelope:
    """Faz parse RFC 5322 (`BytesParser(policy=default)`), extrai `.ics` e sanitiza PII."""
    raw_sha256 = hashlib.sha256(raw_bytes).hexdigest()
    parser = BytesParser(policy=email.policy.default)
    msg = parser.parsebytes(raw_bytes)

    message_id = (
        normalize_message_id(str(msg.get("Message-ID") or ""))
        or f"<sha256-{raw_sha256[:32]}@local.invalid>"
    )
    in_reply_to = normalize_message_id(str(msg.get("In-Reply-To") or ""))
    references = extract_references(str(msg.get("References") or ""))

    thread_root_id = resolve_thread_root_id(
        message_id,
        in_reply_to,
        references,
        repo=repo,
        known_roots=known_roots,
    )

    raw_from = str(msg.get("From") or "").strip()
    display_name, sender_addr = parseaddr(raw_from)
    sender = (sender_addr.strip().lower() or raw_from or "unknown@invalid")
    sender_name = scrub_pii(display_name.strip()) or None

    raw_to = str(msg.get("To") or "").strip()
    _, to_addr = parseaddr(raw_to)
    recipient = (to_addr.strip().lower() or raw_to or None)

    subject = scrub_pii(str(msg.get("Subject") or "").strip())
    received_at = _parse_received_at(str(msg.get("Date") or "").strip() or None, clock)

    dkim_domain = extract_dkim_domain(msg)
    return_path = str(msg.get("Return-Path") or "").strip() or None
    auto_submitted = str(msg.get("Auto-Submitted") or "").strip().lower() or None
    raw_list_unsubscribe = str(msg.get("List-Unsubscribe") or "").strip()
    list_unsubscribe = scrub_pii(raw_list_unsubscribe) or None
    precedence = str(msg.get("Precedence") or "").strip().lower()
    list_id = str(msg.get("List-Id") or "").strip()

    is_bulk_list = bool(list_unsubscribe) or bool(list_id) or precedence in {"bulk", "list", "junk"}

    body_sanitized, calendar_invites = _extract_body_and_invites(msg)

    return RawEmailEnvelope(
        message_id=message_id,
        uid=uid,
        folder=folder,
        in_reply_to=in_reply_to,
        references=references,
        thread_root_id=thread_root_id,
        sender=sender,
        sender_name=sender_name,
        recipient=recipient,
        subject=subject,
        received_at=received_at,
        dkim_domain=dkim_domain,
        return_path=return_path,
        auto_submitted=auto_submitted,
        list_unsubscribe=list_unsubscribe,
        is_bulk_list=is_bulk_list,
        calendar_invites=calendar_invites,
        body_sanitized=body_sanitized,
        raw_sha256=raw_sha256,
    )


# ---------------------------------------------------------------------------
# Filtro determinístico de ruído em massa (antes de qualquer LLM)
# ---------------------------------------------------------------------------


def _extract_domain(addr_or_header: str | None) -> str | None:
    if not addr_or_header:
        return None
    _, addr = parseaddr(addr_or_header)
    target = (addr or addr_or_header).strip().strip("<>").lower()
    if "@" not in target:
        return None
    return target.rsplit("@", 1)[1].strip().rstrip(".") or None


def _matches_ats_domain(domain: str | None, ats_domains: Sequence[str]) -> bool:
    if not domain:
        return False
    lowered = domain.lower().rstrip(".")
    for ats in ats_domains:
        clean_ats = ats.lower().strip().rstrip(".")
        if lowered == clean_ats or lowered.endswith(f".{clean_ats}"):
            return True
    return False


def detect_bulk_noise(envelope: RawEmailEnvelope, config: EmailConfig) -> str | None:
    """Identifica ruído em massa (digests/alertas/newsletters) bloqueando antes do LLM.

    Retorna uma justificativa textual quando o e-mail deve ser descartado como `NOT_RECRUITMENT`,
    ou `None` quando deve seguir para classificação.
    """
    # Convites de calendário (.ics) nunca são descartados pelo filtro de ruído em massa
    if envelope.calendar_invites:
        return None

    sender_lower = envelope.sender.lower()
    subject_lower = envelope.subject.lower()

    # 1. Padrões explícitos de remetentes ignorados configurados em `EmailConfig`
    for pattern in config.ignore_sender_patterns:
        clean_pattern = pattern.strip().lower()
        if clean_pattern and clean_pattern in sender_lower:
            return f"Remetente bloqueado por ignore_sender_patterns ({clean_pattern})"

    sender_domain = _extract_domain(envelope.sender)
    return_path_domain = _extract_domain(envelope.return_path)
    is_from_ats = any(
        _matches_ats_domain(dom, config.ats_domains)
        for dom in (envelope.dkim_domain, sender_domain, return_path_domain)
    )

    # 2. List-Unsubscribe / cabeçalhos de lista em massa fora de ATS confiável
    if envelope.is_bulk_list:
        if any(hint in subject_lower for hint in _BULK_SUBJECT_HINTS):
            return "Digest/alerta de vagas em massa (List-Unsubscribe + assunto de alerta)"

        local_part = sender_lower.split("@", 1)[0] if "@" in sender_lower else sender_lower
        if any(hint in local_part for hint in _BULK_LOCAL_HINTS):
            return f"Remetente de lista em massa ({local_part}@)"

        if not is_from_ats:
            return "Mensagem em massa não-ATS com cabeçalho de lista (List-Unsubscribe/List-Id)"

    # 3. Alertas explícitos de job boards mesmo sem List-Unsubscribe
    if not is_from_ats and any(hint in subject_lower for hint in _BULK_SUBJECT_HINTS):
        return "Alerta/digest genérico de job board"

    return None


def is_bulk_noise(envelope: RawEmailEnvelope, config: EmailConfig) -> bool:
    """Atalho booleano para `detect_bulk_noise(envelope, config) is not None`."""
    return detect_bulk_noise(envelope, config) is not None
