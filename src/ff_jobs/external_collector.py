"""Coletor HTTP/HTML seguro (SSRF-hardened), conversor Markdown e normalização Tier 1."""

from __future__ import annotations

import html
import ipaddress
import json
import os
import re
import socket
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Final
from urllib.parse import parse_qs, urljoin, urlsplit

import httpx
import yaml

from ff_jobs.rebase import CatalogMeta
from ff_jobs.salary import infer_contract_model, resolve_job_salary
from ff_jobs.schemas import (
    _LEXICAL_SYNONYMS,
    CollectedExternalJob,
    CollectionMethod,
    JobSpec,
    SalaryInfo,
    strip_nul_bytes,
)

DEFAULT_ENRICH_TIMEOUT: Final[float] = 15.0
DEFAULT_ENRICH_CONNECT_TIMEOUT: Final[float] = 5.0
DEFAULT_ENRICH_DOMAIN_DELAY: Final[float] = 1.0
ENRICH_TIMEOUT_ENV_VAR: Final[str] = "FF_JOBS_ENRICH_TIMEOUT"
ENRICH_DOMAIN_DELAY_ENV_VAR: Final[str] = "FF_JOBS_ENRICH_DOMAIN_DELAY"

MAX_HTML_BYTES: Final[int] = 2 * 1024 * 1024  # 2 MiB
MAX_JSON_BYTES: Final[int] = 5 * 1024 * 1024  # 5 MiB
MAX_REDIRECT_HOPS: Final[int] = 5
MIN_AUTO_DESCRIPTION_CHARS: Final[int] = 100

ALLOWED_HIRING_MODELS: Final[frozenset[str]] = frozenset(
    {"clt", "pj", "eor", "nao-informado"}
)
ALLOWED_MANUAL_JD_EXTENSIONS: Final[frozenset[str]] = frozenset({".md", ".markdown"})

_CGNAT_NETWORK: Final[ipaddress.IPv4Network] = ipaddress.IPv4Network("100.64.0.0/10")

_LOGIN_PATH_HINTS: Final[tuple[str, ...]] = (
    "/login",
    "/signin",
    "/sign-in",
    "/authwall",
    "/uas/login",
    "/checkpoint/",
)
_LOGIN_HOSTS: Final[frozenset[str]] = frozenset(
    {
        "accounts.google.com",
        "login.microsoftonline.com",
        "auth0.com",
    }
)
_ANTIBOT_HTML_PATTERNS: Final[tuple[re.Pattern[str], ...]] = (
    re.compile(r"cf-challenge|__cf_chl_|just a moment\.\.\.", re.IGNORECASE),
    re.compile(r"checking your browser before accessing", re.IGNORECASE),
    re.compile(r"enable javascript and cookies to continue", re.IGNORECASE),
    re.compile(r"g-recaptcha|hcaptcha\.com/1/api\.js|challenges\.cloudflare\.com", re.IGNORECASE),
)

_SHORT_OR_AMBIGUOUS_SLUGS: Final[frozenset[str]] = frozenset(
    {"go", "c", "r", "sql", "ios", "llm", "sre", "ai", "ml", "qa", "ui", "ux"}
)

_GO_PHRASE_BLACKLIST_AFTER: Final[frozenset[str]] = frozenset(
    {
        "to",
        "through",
        "beyond",
        "live",
        "back",
        "out",
        "into",
        "for",
        "about",
        "ahead",
        "over",
        "up",
        "down",
        "away",
        "far",
        "wrong",
        "well",
        "fast",
        "slow",
        "further",
        "deep",
        "deeper",
        "native",
        "public",
        "green",
        "global",
    }
)
_GO_PHRASE_BLACKLIST_BEFORE: Final[frozenset[str]] = frozenset(
    {
        "to",
        "will",
        "can",
        "could",
        "would",
        "should",
        "must",
        "may",
        "might",
        "let",
        "lets",
        "we",
        "you",
        "they",
        "the",
        "ready",
        "here",
        "there",
    }
)


def _utc_now() -> datetime:
    return datetime.now(UTC)


class CollectorError(Exception):
    """Exceção base do coletor externo."""


class CollectorTransientError(CollectorError):
    """Erro transitório elegível para retentativa com backoff (`5xx`, `429`, timeout, DNS)."""

    def __init__(self, message: str, *, retry_after_seconds: float | None = None) -> None:
        super().__init__(message)
        self.retry_after_seconds = retry_after_seconds


class CollectorTerminalError(CollectorError):
    """Erro terminal (`404`, `410`, SSRF, URL inválida, excesso de redirects)."""


class CollectorNeedsManualError(CollectorError):
    """Bloqueio que exige fornecimento manual (`401`/`403`, login, anti-bot, SPA, > limite)."""


ResolverFn = Callable[[str, int], list[tuple[Any, Any, Any, Any, tuple[Any, ...]]]]


def resolve_enrich_timeout(
    cli_timeout: float | None = None,
    env: Mapping[str, str] | None = None,
) -> float:
    """Resolve timeout de leitura HTTP (`default < FF_JOBS_ENRICH_TIMEOUT < CLI`)."""
    if cli_timeout is not None:
        return max(1.0, float(cli_timeout))
    source_env = os.environ if env is None else env
    raw = source_env.get(ENRICH_TIMEOUT_ENV_VAR, "").strip()
    if raw:
        try:
            return max(1.0, float(raw))
        except ValueError:
            pass
    return DEFAULT_ENRICH_TIMEOUT


def resolve_domain_delay(env: Mapping[str, str] | None = None) -> float:
    """Resolve intervalo mínimo entre requisições ao mesmo domínio."""
    source_env = os.environ if env is None else env
    raw = source_env.get(ENRICH_DOMAIN_DELAY_ENV_VAR, "").strip()
    if raw:
        try:
            return max(0.0, float(raw))
        except ValueError:
            pass
    return DEFAULT_ENRICH_DOMAIN_DELAY


def _is_noncanonical_ip_literal(host: str) -> bool:
    """Detecta literais IPv4 não canônicos (hex, octal, decimal inteiro ou abreviado)."""
    cleaned = host.strip().strip("[]")
    if not cleaned:
        return True
    if re.fullmatch(r"\d+", cleaned):
        return True
    if re.fullmatch(r"0[xX][0-9a-fA-F]+", cleaned):
        return True
    parts = cleaned.split(".")
    if len(parts) in (2, 3, 4) and all(
        re.fullmatch(r"(?:0[xX][0-9a-fA-F]+|\d+)", p) for p in parts
    ):
        if len(parts) != 4:
            return True
        for part in parts:
            if part.lower().startswith("0x"):
                return True
            if len(part) > 1 and part.startswith("0"):
                return True
    return False


def _unwrap_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> tuple[
    ipaddress.IPv4Address | ipaddress.IPv6Address, ...
]:
    """Desembrulha IPv4-mapped IPv6 (`::ffff:...`), `6to4` e `teredo` para checagem profunda."""
    candidates: list[ipaddress.IPv4Address | ipaddress.IPv6Address] = [ip]
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped is not None:
            candidates.append(ip.ipv4_mapped)
        if ip.sixtofour is not None:
            candidates.append(ip.sixtofour)
        if ip.teredo is not None:
            candidates.extend(ip.teredo)
    return tuple(candidates)


def _is_forbidden_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    for candidate in _unwrap_ip(ip):
        if isinstance(candidate, ipaddress.IPv4Address) and candidate in _CGNAT_NETWORK:
            return True
        if (
            not candidate.is_global
            or candidate.is_private
            or candidate.is_loopback
            or candidate.is_link_local
            or candidate.is_multicast
            or candidate.is_reserved
            or candidate.is_unspecified
        ):
            return True
    return False


def _default_dns_resolver(host: str, port: int) -> list[tuple[Any, Any, Any, Any, tuple[Any, ...]]]:
    return socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)


def validate_url_ssrf(
    url: str,
    *,
    resolver: ResolverFn | None = None,
) -> tuple[str, str, int]:
    """Valida URL contra SSRF (esquema, credenciais, IPs não canônicos e faixas privadas).

    Nota de segurança (RNF-SEC-001): esta validação resolve DNS antes da conexão HTTP sem
    fixação de IP no socket TCP, mantendo janela teórica residual de *DNS rebinding* (TOCTOU).
    Retorna `(url_normalizada, hostname, port)`.
    """
    cleaned = strip_nul_bytes(url).strip()
    if not cleaned:
        raise CollectorTerminalError("URL vazia rejeitada.")

    try:
        parsed = urlsplit(cleaned)
    except ValueError as exc:
        raise CollectorTerminalError(f"URL malformada: {cleaned!r}") from exc

    scheme = parsed.scheme.lower()
    if scheme not in ("http", "https"):
        raise CollectorTerminalError(
            f"Esquema de URL proibido ({scheme!r}): apenas http/https são permitidos."
        )
    if parsed.username is not None or parsed.password is not None:
        raise CollectorTerminalError(
            "URLs com credenciais embutidas (user:pass@host) são proibidas por segurança."
        )
    host = (parsed.hostname or "").strip()
    if not host:
        raise CollectorTerminalError(f"Hostname ausente na URL: {cleaned!r}")

    if _is_noncanonical_ip_literal(host):
        raise CollectorTerminalError(
            f"Literal IP não canônico bloqueado por mitigação SSRF: {host!r}"
        )

    try:
        port = parsed.port or (443 if scheme == "https" else 80)
    except ValueError as exc:
        raise CollectorTerminalError(f"Porta inválida na URL: {cleaned!r}") from exc

    # Se host já for literal IP, valida diretamente antes do DNS
    try:
        literal_ip = ipaddress.ip_address(host.split("%", 1)[0])
    except ValueError:
        literal_ip = None

    if literal_ip is not None:
        if _is_forbidden_ip(literal_ip):
            raise CollectorTerminalError(
                f"Endereço IP proibido por mitigação SSRF: {literal_ip}"
            )
        return cleaned, host.lower(), port

    active_resolver = resolver or _default_dns_resolver
    try:
        addr_info = active_resolver(host, port)
    except OSError as exc:
        raise CollectorTransientError(f"Falha temporária de DNS para {host!r}: {exc}") from exc

    if not addr_info:
        raise CollectorTransientError(f"DNS não retornou endereços para {host!r}.")

    for entry in addr_info:
        sockaddr = entry[4]
        if not sockaddr:
            continue
        raw_ip = str(sockaddr[0]).split("%", 1)[0]
        try:
            resolved_ip = ipaddress.ip_address(raw_ip)
        except ValueError as exc:
            raise CollectorTerminalError(f"IP inválido retornado pelo DNS: {raw_ip!r}") from exc
        if _is_forbidden_ip(resolved_ip):
            raise CollectorTerminalError(
                f"Destino bloqueado por mitigação SSRF ({host} -> {resolved_ip})."
            )

    return cleaned, host.lower(), port


def _parse_retry_after(header_val: str | None, now: datetime) -> float | None:
    if not header_val:
        return None
    raw = header_val.strip()
    if not raw:
        return None
    try:
        return max(0.0, float(raw))
    except ValueError:
        pass
    try:
        parsed_dt = parsedate_to_datetime(raw)
        if parsed_dt.tzinfo is None:
            parsed_dt = parsed_dt.replace(tzinfo=UTC)
        return max(0.0, (parsed_dt - now).total_seconds())
    except (TypeError, ValueError):
        return None


# ---------------------------------------------------------------------------
# Parser HTML -> Markdown e Extratores JSON-LD / OpenGraph (stdlib html.parser)
# ---------------------------------------------------------------------------


class _HTMLToMarkdownParser(HTMLParser):
    """Converte HTML de descrições de vagas em Markdown limpo preservando estrutura."""

    _SKIP_TAGS = frozenset({"script", "style", "noscript", "svg", "template"})
    _BLOCK_TAGS = frozenset({"p", "div", "section", "article", "blockquote", "tr"})
    _HEADING_TAGS = {"h1": "# ", "h2": "## ", "h3": "### ", "h4": "#### "}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._chunks: list[str] = []
        self._skip_depth = 0
        self._list_depth = 0
        self._in_li = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        low = tag.lower()
        if low in self._SKIP_TAGS:
            self._skip_depth += 1
            return
        if self._skip_depth > 0:
            return
        if low in self._HEADING_TAGS:
            self._chunks.append(f"\n\n{self._HEADING_TAGS[low]}")
        elif low in ("ul", "ol"):
            self._list_depth += 1
            self._chunks.append("\n")
        elif low == "li":
            self._in_li = True
            indent = "  " * max(0, self._list_depth - 1)
            self._chunks.append(f"\n{indent}- ")
        elif low == "br":
            self._chunks.append("\n")
        elif low in self._BLOCK_TAGS:
            self._chunks.append("\n\n")

    def handle_endtag(self, tag: str) -> None:
        low = tag.lower()
        if low in self._SKIP_TAGS:
            self._skip_depth = max(0, self._skip_depth - 1)
            return
        if self._skip_depth > 0:
            return
        if low in self._HEADING_TAGS or low in self._BLOCK_TAGS:
            self._chunks.append("\n\n")
        elif low in ("ul", "ol"):
            self._list_depth = max(0, self._list_depth - 1)
            self._chunks.append("\n")
        elif low == "li":
            self._in_li = False
            self._chunks.append("\n")

    def handle_data(self, data: str) -> None:
        if self._skip_depth > 0:
            return
        if not data:
            return
        collapsed = re.sub(r"[ \t\r\f\v]+", " ", data.replace("\n", " "))
        if collapsed.strip():
            self._chunks.append(collapsed)
        elif self._chunks and not self._chunks[-1].endswith((" ", "\n")):
            self._chunks.append(" ")

    def to_markdown(self) -> str:
        raw = strip_nul_bytes("".join(self._chunks))
        lines = [line.strip() for line in raw.splitlines()]
        normalized_lines: list[str] = []
        blank_streak = 0
        for line in lines:
            if not line:
                blank_streak += 1
                if blank_streak <= 1:
                    normalized_lines.append("")
            else:
                blank_streak = 0
                normalized_lines.append(line)
        return "\n".join(normalized_lines).strip()


def html_to_markdown(raw_html: str) -> str:
    """Converte HTML arbitrário em Markdown limpo usando apenas `html.parser`."""
    if not raw_html or not raw_html.strip():
        return ""
    unescaped = html.unescape(strip_nul_bytes(raw_html))
    parser = _HTMLToMarkdownParser()
    parser.feed(unescaped)
    parser.close()
    return parser.to_markdown()


class _MetadataHTMLParser(HTMLParser):
    """Extrai blocos JSON-LD, meta tags OpenGraph/description e `<title>` de HTML."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.jsonld_blocks: list[str] = []
        self.meta_tags: dict[str, str] = {}
        self.title_text: str = ""
        self._in_jsonld = False
        self._jsonld_buf: list[str] = []
        self._in_title = False
        self._title_buf: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        low = tag.lower()
        attr_map = {k.lower(): (v or "") for k, v in attrs if k}
        if low == "script":
            script_type = attr_map.get("type", "").split(";", 1)[0].strip().lower()
            if script_type == "application/ld+json":
                self._in_jsonld = True
                self._jsonld_buf = []
        elif low == "title":
            self._in_title = True
            self._title_buf = []
        elif low == "meta":
            key = (attr_map.get("property") or attr_map.get("name") or "").strip().lower()
            content = attr_map.get("content", "").strip()
            if key and content and key not in self.meta_tags:
                self.meta_tags[key] = strip_nul_bytes(content)

    def handle_endtag(self, tag: str) -> None:
        low = tag.lower()
        if low == "script" and self._in_jsonld:
            self._in_jsonld = False
            block = "".join(self._jsonld_buf).strip()
            if block:
                self.jsonld_blocks.append(block)
            self._jsonld_buf = []
        elif low == "title" and self._in_title:
            self._in_title = False
            self.title_text = strip_nul_bytes("".join(self._title_buf)).strip()
            self._title_buf = []

    def handle_data(self, data: str) -> None:
        if self._in_jsonld:
            self._jsonld_buf.append(data)
        elif self._in_title:
            self._title_buf.append(data)


def _find_job_posting_nodes(node: Any) -> list[dict[str, Any]]:
    found: list[dict[str, Any]] = []
    if isinstance(node, list):
        for item in node:
            found.extend(_find_job_posting_nodes(item))
    elif isinstance(node, dict):
        raw_type = node.get("@type")
        types = (
            [str(t).lower() for t in raw_type]
            if isinstance(raw_type, list)
            else ([str(raw_type).lower()] if raw_type is not None else [])
        )
        if any(t == "jobposting" or t.endswith(":jobposting") for t in types):
            found.append(node)
        if "@graph" in node:
            found.extend(_find_job_posting_nodes(node["@graph"]))
    return found


def _extract_jsonld_location(job_node: Mapping[str, Any]) -> tuple[str | None, str | None]:
    loc_type = str(job_node.get("jobLocationType") or "").strip().upper()
    work_mode = "remote" if "TELECOMMUTE" in loc_type else None

    raw_loc = job_node.get("jobLocation")
    locations: list[str] = []
    loc_items = raw_loc if isinstance(raw_loc, list) else [raw_loc]
    for item in loc_items:
        if isinstance(item, str) and item.strip():
            locations.append(item.strip())
        elif isinstance(item, Mapping):
            addr = item.get("address")
            if isinstance(addr, str) and addr.strip():
                locations.append(addr.strip())
            elif isinstance(addr, Mapping):
                parts = [
                    str(addr.get(k) or "").strip()
                    for k in ("addressLocality", "addressRegion", "addressCountry")
                    if str(addr.get(k) or "").strip()
                ]
                if parts:
                    locations.append(", ".join(parts))

    if work_mode == "remote":
        if locations:
            return f"Remote ({'; '.join(locations)})", "remote"
        return "Remote", "remote"
    return ("; ".join(locations) if locations else None), work_mode


def _extract_jsonld_salary(
    base_salary: Any,
) -> tuple[float | None, float | None, str | None, str | None]:
    if not isinstance(base_salary, Mapping):
        return None, None, None, None
    currency_raw = str(base_salary.get("currency") or "").strip().upper()
    currency = currency_raw or None

    val_obj = base_salary.get("value")
    if isinstance(val_obj, int | float):
        v = float(val_obj)
        return v, v, currency, None

    if not isinstance(val_obj, Mapping):
        return None, None, currency, None

    min_v = val_obj.get("minValue")
    max_v = val_obj.get("maxValue")
    single_v = val_obj.get("value")
    sal_min = float(min_v) if isinstance(min_v, int | float) and min_v > 0 else None
    sal_max = float(max_v) if isinstance(max_v, int | float) and max_v > 0 else None
    if sal_min is None and sal_max is None and isinstance(single_v, int | float) and single_v > 0:
        sal_min = float(single_v)
        sal_max = float(single_v)
    unit_raw = str(val_obj.get("unitText") or base_salary.get("unitText") or "").strip().upper()
    interval = unit_raw or None
    return sal_min, sal_max, currency, interval


def _map_employment_types(raw: Any) -> list[str]:
    if raw is None:
        return []
    tokens = raw if isinstance(raw, list) else [raw]
    text = " ".join(str(t).lower() for t in tokens)
    found: list[str] = []
    if "clt" in text:
        found.append("clt")
    if "contractor" in text or "pj" in text or "b2b" in text:
        found.append("pj")
    if "eor" in text:
        found.append("eor")
    return found


# ---------------------------------------------------------------------------
# Detecção e Parsers de APIs JSON Públicas ATS (Greenhouse / Lever / Ashby)
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class _ATSTarget:
    provider: CollectionMethod
    api_url: str
    board_or_org: str
    posting_id: str


def _detect_ats_target(url: str) -> _ATSTarget | None:
    parsed = urlsplit(url.strip())
    host = (parsed.hostname or "").lower()
    segments = [seg for seg in parsed.path.split("/") if seg]
    query = parse_qs(parsed.query)

    # 1. Greenhouse
    if "gh_jid" in query and query["gh_jid"]:
        gh_id = query["gh_jid"][0].strip()
        if gh_id:
            board = ""
            if host in (
                "boards.greenhouse.io",
                "job-boards.greenhouse.io",
                "job-boards.eu.greenhouse.io",
            ):
                board = segments[0] if segments else ""
            elif "for" in query and query["for"]:
                board = query["for"][0].strip()
            elif segments and segments[0] not in ("jobs", "careers", "job"):
                board = segments[0]
            if board:
                return _ATSTarget(
                    provider="greenhouse_api",
                    api_url=f"https://boards-api.greenhouse.io/v1/boards/{board}/jobs/{gh_id}?content=true",
                    board_or_org=board,
                    posting_id=gh_id,
                )

    if host in ("boards.greenhouse.io", "job-boards.greenhouse.io", "job-boards.eu.greenhouse.io"):
        if len(segments) >= 3 and segments[1] == "jobs":
            board, job_id = segments[0], segments[2]
            return _ATSTarget(
                provider="greenhouse_api",
                api_url=f"https://boards-api.greenhouse.io/v1/boards/{board}/jobs/{job_id}?content=true",
                board_or_org=board,
                posting_id=job_id,
            )

    # 2. Lever
    if host in ("jobs.lever.co", "jobs.eu.lever.co") and len(segments) >= 2:
        company, posting_id = segments[0], segments[1]
        api_host = "api.eu.lever.co" if host == "jobs.eu.lever.co" else "api.lever.co"
        return _ATSTarget(
            provider="lever_api",
            api_url=f"https://{api_host}/v0/postings/{company}/{posting_id}?mode=json",
            board_or_org=company,
            posting_id=posting_id,
        )

    # 3. Ashby
    if host == "jobs.ashbyhq.com" and len(segments) >= 2:
        org, posting_id = segments[0], segments[1]
        return _ATSTarget(
            provider="ashby_api",
            api_url=f"https://api.ashbyhq.com/posting-api/job-board/{org}?includeCompensation=true",
            board_or_org=org,
            posting_id=posting_id,
        )

    return None


def _parse_greenhouse_payload(
    data: Mapping[str, Any], target: _ATSTarget, source_url: str
) -> CollectedExternalJob | None:
    content_html = str(data.get("content") or "")
    description_md = html_to_markdown(content_html)
    if len(description_md) < MIN_AUTO_DESCRIPTION_CHARS:
        return None

    loc_obj = data.get("location")
    location = str(loc_obj.get("name") or "").strip() if isinstance(loc_obj, Mapping) else None
    if not location:
        location = None
    work_mode = "remote" if location and "remote" in location.lower() else None

    company_obj = data.get("company")
    company_name = (
        str(company_obj.get("name") or "").strip()
        if isinstance(company_obj, Mapping)
        else None
    ) or target.board_or_org.replace("-", " ").title()

    published_at = (
        str(data.get("first_published") or data.get("updated_at") or "").strip() or None
    )
    apply_url = str(data.get("absolute_url") or source_url).strip()

    return CollectedExternalJob(
        collection_method="greenhouse_api",
        title=str(data.get("title") or "").strip() or None,
        company_name=company_name,
        location=location,
        work_mode=work_mode,
        published_at=published_at,
        apply_url=apply_url,
        description_md=description_md,
    )


def _parse_lever_payload(
    data: Mapping[str, Any], target: _ATSTarget, source_url: str
) -> CollectedExternalJob | None:
    parts_md: list[str] = []
    main_desc = html_to_markdown(str(data.get("description") or data.get("descriptionPlain") or ""))
    if main_desc:
        parts_md.append(main_desc)

    lists_raw = data.get("lists")
    if isinstance(lists_raw, list):
        for section in lists_raw:
            if not isinstance(section, Mapping):
                continue
            sec_title = str(section.get("text") or "").strip()
            sec_body = html_to_markdown(str(section.get("content") or ""))
            if sec_title and sec_body:
                parts_md.append(f"## {sec_title}\n\n{sec_body}")
            elif sec_body:
                parts_md.append(sec_body)

    additional_md = html_to_markdown(
        str(data.get("additional") or data.get("additionalPlain") or "")
    )
    if additional_md:
        parts_md.append(additional_md)

    description_md = "\n\n".join(parts_md).strip()
    if len(description_md) < MIN_AUTO_DESCRIPTION_CHARS:
        return None

    categories = data.get("categories")
    location: str | None = None
    commitment: str | None = None
    if isinstance(categories, Mapping):
        raw_loc = categories.get("location")
        if isinstance(raw_loc, str) and raw_loc.strip():
            location = raw_loc.strip()
        raw_comm = categories.get("commitment")
        if isinstance(raw_comm, str) and raw_comm.strip():
            commitment = raw_comm.strip()

    workplace = str(data.get("workplaceType") or "").strip().lower()
    work_mode = "remote" if workplace == "remote" else ("hybrid" if workplace == "hybrid" else None)
    if work_mode is None and location and "remote" in location.lower():
        work_mode = "remote"

    published_at: str | None = None
    created_ms = data.get("createdAt")
    if isinstance(created_ms, int | float) and created_ms > 0:
        published_at = datetime.fromtimestamp(float(created_ms) / 1000.0, tz=UTC).isoformat()

    sal_min: float | None = None
    sal_max: float | None = None
    sal_curr: str | None = None
    sal_interval: str | None = None
    sal_range = data.get("salaryRange")
    if isinstance(sal_range, Mapping):
        if isinstance(sal_range.get("min"), int | float) and sal_range["min"] > 0:
            sal_min = float(sal_range["min"])
        if isinstance(sal_range.get("max"), int | float) and sal_range["max"] > 0:
            sal_max = float(sal_range["max"])
        if sal_range.get("currency"):
            sal_curr = str(sal_range["currency"]).strip().upper()
        if sal_range.get("interval"):
            sal_interval = str(sal_range["interval"]).strip().upper()

    return CollectedExternalJob(
        collection_method="lever_api",
        title=str(data.get("text") or "").strip() or None,
        company_name=target.board_or_org.replace("-", " ").title(),
        location=location,
        work_mode=work_mode,
        published_at=published_at,
        apply_url=str(data.get("hostedUrl") or source_url).strip(),
        description_md=description_md,
        salary_min=sal_min,
        salary_max=sal_max,
        salary_currency=sal_curr,
        salary_interval=sal_interval,
        hiring_models=_map_employment_types(commitment),
    )


def _parse_ashby_payload(
    data: Mapping[str, Any], target: _ATSTarget, source_url: str
) -> CollectedExternalJob | None:
    jobs_raw = data.get("jobs")
    if not isinstance(jobs_raw, list):
        return None

    matched: Mapping[str, Any] | None = None
    for item in jobs_raw:
        if not isinstance(item, Mapping):
            continue
        item_id = str(item.get("id") or "").strip()
        job_url = str(item.get("jobUrl") or "").strip()
        if item_id == target.posting_id or job_url.rstrip("/").endswith(f"/{target.posting_id}"):
            matched = item
            break

    if matched is None:
        return None

    raw_html = str(matched.get("descriptionHtml") or "")
    description_md = (
        html_to_markdown(raw_html)
        if raw_html.strip()
        else strip_nul_bytes(str(matched.get("descriptionPlain") or "")).strip()
    )
    if len(description_md) < MIN_AUTO_DESCRIPTION_CHARS:
        return None

    location = str(matched.get("location") or "").strip() or None
    is_remote = bool(matched.get("isRemote", False))
    work_mode = "remote" if is_remote or (location and "remote" in location.lower()) else None

    sal_raw: str | None = None
    sal_min: float | None = None
    sal_max: float | None = None
    sal_curr: str | None = None
    sal_interval: str | None = None
    comp = matched.get("compensation")
    if isinstance(comp, Mapping):
        raw_sum = comp.get("compensationTierSummary") or comp.get(
            "scrapeableCompensationSalarySummary"
        )
        if isinstance(raw_sum, str) and raw_sum.strip():
            sal_raw = raw_sum.strip()
        comps = comp.get("summaryComponents")
        if isinstance(comps, list):
            for c_item in comps:
                if not isinstance(c_item, Mapping):
                    continue
                if str(c_item.get("compensationType") or "").lower() == "salary":
                    if isinstance(c_item.get("minValue"), int | float):
                        sal_min = float(c_item["minValue"])
                    if isinstance(c_item.get("maxValue"), int | float):
                        sal_max = float(c_item["maxValue"])
                    if c_item.get("currencyCode"):
                        sal_curr = str(c_item["currencyCode"]).strip().upper()
                    if c_item.get("interval"):
                        sal_interval = str(c_item["interval"]).strip().upper()
                    break

    return CollectedExternalJob(
        collection_method="ashby_api",
        title=str(matched.get("title") or "").strip() or None,
        company_name=target.board_or_org.replace("-", " ").title(),
        location=location,
        work_mode=work_mode,
        published_at=str(matched.get("publishedAt") or "").strip() or None,
        apply_url=str(matched.get("jobUrl") or source_url).strip(),
        description_md=description_md,
        salary_raw=sal_raw,
        salary_min=sal_min,
        salary_max=sal_max,
        salary_currency=sal_curr,
        salary_interval=sal_interval,
        hiring_models=_map_employment_types(matched.get("employmentType")),
    )


# ---------------------------------------------------------------------------
# HTTPExternalJobCollector (isolado de REBASE_API_TOKEN)
# ---------------------------------------------------------------------------


class HTTPExternalJobCollector:
    """Coletor HTTP leve em camadas (ATS JSON -> JSON-LD -> OpenGraph) com mitigação SSRF."""

    def __init__(
        self,
        *,
        transport: httpx.BaseTransport | None = None,
        http_client: httpx.Client | None = None,
        resolver: ResolverFn | None = None,
        sleep_fn: Callable[[float], None] = time.sleep,
        clock: Callable[[], datetime] = _utc_now,
        domain_delay: float | None = None,
    ) -> None:
        self._resolver = resolver
        self._sleep_fn = sleep_fn
        self._clock = clock
        self._domain_delay = (
            float(domain_delay) if domain_delay is not None else resolve_domain_delay()
        )
        self._last_domain_request: dict[str, datetime] = {}

        if http_client is not None:
            self._client = http_client
            self._owns_client = False
        else:
            # Instância dedicada sem Authorization/REBASE_API_TOKEN (RNF-SEC-003)
            self._client = httpx.Client(
                follow_redirects=False,
                headers={
                    "User-Agent": "ff-jobs/0.2.0 (+local-cli)",
                    "Accept": "text/html,application/json;q=0.9,*/*;q=0.8",
                },
                transport=transport,
            )
            self._owns_client = True

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def __enter__(self) -> HTTPExternalJobCollector:
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        self.close()

    def _respect_domain_delay(self, host: str) -> None:
        if self._domain_delay <= 0:
            return
        now = self._clock()
        prev = self._last_domain_request.get(host)
        if prev is not None:
            elapsed = (now - prev).total_seconds()
            if elapsed < self._domain_delay:
                self._sleep_fn(self._domain_delay - elapsed)
        self._last_domain_request[host] = self._clock()

    def _fetch_safe(
        self,
        url: str,
        *,
        timeout: float,
        max_bytes: int,
    ) -> tuple[str, bytes]:
        current_url, host, _ = validate_url_ssrf(url, resolver=self._resolver)
        req_timeout = httpx.Timeout(
            connect=DEFAULT_ENRICH_CONNECT_TIMEOUT,
            read=timeout,
            write=10.0,
            pool=5.0,
        )

        for hop in range(MAX_REDIRECT_HOPS + 1):
            self._respect_domain_delay(host)
            try:
                with self._client.stream("GET", current_url, timeout=req_timeout) as response:
                    status = response.status_code

                    if status in (301, 302, 303, 307, 308):
                        location = (response.headers.get("Location") or "").strip()
                        if not location:
                            raise CollectorTerminalError(
                                f"Redirect HTTP {status} sem header Location em {current_url}."
                            )
                        if hop >= MAX_REDIRECT_HOPS:
                            raise CollectorTerminalError(
                                f"Excesso de redirecionamentos (> {MAX_REDIRECT_HOPS}) para {url}."
                            )
                        next_url = urljoin(current_url, location)
                        parsed_next = urlsplit(next_url)
                        next_host = (parsed_next.hostname or "").lower()
                        next_path = parsed_next.path.lower()
                        if next_host in _LOGIN_HOSTS or any(
                            hint in next_path for hint in _LOGIN_PATH_HINTS
                        ):
                            raise CollectorNeedsManualError(
                                f"Redirecionado para página de login ({next_url}). "
                                "Use --jd-file ou --jd-stdin."
                            )
                        current_url, host, _ = validate_url_ssrf(
                            next_url, resolver=self._resolver
                        )
                        continue

                    if status in (401, 403):
                        raise CollectorNeedsManualError(
                            f"Acesso bloqueado (HTTP {status}) em {current_url}. "
                            "Forneça a descrição com --jd-file ou --jd-stdin."
                        )
                    if status in (404, 410):
                        raise CollectorTerminalError(
                            f"Página da vaga não encontrada/expirada (HTTP {status}) "
                            f"em {current_url}."
                        )
                    if status == 429 or 500 <= status < 600:
                        retry_after = _parse_retry_after(
                            response.headers.get("Retry-After"),
                            self._clock(),
                        )
                        raise CollectorTransientError(
                            f"Erro HTTP transitório {status} ao acessar {current_url}.",
                            retry_after_seconds=retry_after,
                        )
                    if status >= 400:
                        raise CollectorTerminalError(
                            f"Erro HTTP {status} ao acessar {current_url}."
                        )

                    raw_len = response.headers.get("Content-Length")
                    if raw_len is not None:
                        try:
                            if int(raw_len.strip()) > max_bytes:
                                raise CollectorNeedsManualError(
                                    f"Corpo da resposta excede limite de {max_bytes} bytes "
                                    f"em {current_url}."
                                )
                        except ValueError:
                            pass

                    buf = bytearray()
                    for chunk in response.iter_bytes():
                        buf.extend(chunk)
                        if len(buf) > max_bytes:
                            raise CollectorNeedsManualError(
                                f"Corpo da resposta excedeu limite de {max_bytes} bytes "
                                f"durante streaming em {current_url}."
                            )
                    return current_url, bytes(buf)
            except (httpx.TimeoutException, httpx.ConnectError, httpx.RemoteProtocolError) as exc:
                raise CollectorTransientError(
                    f"Falha de rede/timeout ao acessar {current_url}: {exc}"
                ) from exc
            except httpx.TransportError as exc:
                raise CollectorTransientError(
                    f"Erro de transporte HTTP ao acessar {current_url}: {exc}"
                ) from exc

        raise CollectorTerminalError(f"Excesso de redirecionamentos para {url}.")

    def _try_ats_collection(
        self, url: str, *, timeout: float
    ) -> tuple[CollectedExternalJob | None, list[str]]:
        target = _detect_ats_target(url)
        if target is None:
            return None, []
        warnings: list[str] = []
        try:
            final_url, raw_bytes = self._fetch_safe(
                target.api_url, timeout=timeout, max_bytes=MAX_JSON_BYTES
            )
        except CollectorTransientError:
            raise
        except (CollectorTerminalError, CollectorNeedsManualError) as exc:
            warnings.append(
                f"API ATS ({target.provider}) indisponível ({exc}); degradando para HTML."
            )
            return None, warnings

        try:
            payload = json.loads(raw_bytes.decode("utf-8", errors="replace"))
        except ValueError:
            warnings.append(f"JSON inválido na API ATS ({target.provider}); degradando para HTML.")
            return None, warnings

        if not isinstance(payload, Mapping):
            return None, [
                f"Formato inesperado na API ATS ({target.provider}); degradando para HTML."
            ]

        parsed: CollectedExternalJob | None = None
        if target.provider == "greenhouse_api":
            parsed = _parse_greenhouse_payload(payload, target, final_url)
        elif target.provider == "lever_api":
            parsed = _parse_lever_payload(payload, target, final_url)
        elif target.provider == "ashby_api":
            parsed = _parse_ashby_payload(payload, target, final_url)

        if parsed is None:
            warnings.append(
                f"API ATS ({target.provider}) sem descrição suficiente; degradando para HTML."
            )
        return parsed, warnings

    def collect(self, url: str, *, timeout: float = DEFAULT_ENRICH_TIMEOUT) -> CollectedExternalJob:
        """Coleta dados estruturados da URL externa em camadas determinísticas."""
        clean_url, _, _ = validate_url_ssrf(url, resolver=self._resolver)

        # Camada 1: APIs JSON públicas de ATS
        ats_job, warnings = self._try_ats_collection(clean_url, timeout=timeout)
        if ats_job is not None:
            return ats_job

        # Camada 2: HTML leve (GET único) -> JSON-LD JobPosting -> OpenGraph/title
        final_url, html_bytes = self._fetch_safe(
            clean_url, timeout=timeout, max_bytes=MAX_HTML_BYTES
        )
        raw_html = strip_nul_bytes(html_bytes.decode("utf-8", errors="replace"))

        meta_parser = _MetadataHTMLParser()
        meta_parser.feed(raw_html)
        meta_parser.close()

        # Verifica bloqueios anti-bot / login antes de aceitar conteúdo curto
        body_markdown = html_to_markdown(raw_html)
        if any(pat.search(raw_html) for pat in _ANTIBOT_HTML_PATTERNS) and (
            len(body_markdown) < 300
        ):
            raise CollectorNeedsManualError(
                f"Bloqueio anti-bot/CAPTCHA detectado em {final_url}. "
                "Forneça a descrição via --jd-file ou --jd-stdin."
            )

        # 2a. JSON-LD JobPosting
        for block in meta_parser.jsonld_blocks:
            try:
                loaded = json.loads(block)
            except ValueError:
                continue
            nodes = _find_job_posting_nodes(loaded)
            for node in nodes:
                desc_md = html_to_markdown(str(node.get("description") or ""))
                if len(desc_md) < MIN_AUTO_DESCRIPTION_CHARS:
                    continue
                org = node.get("hiringOrganization")
                company_name = (
                    str(org.get("name") or "").strip()
                    if isinstance(org, Mapping)
                    else (str(org).strip() if isinstance(org, str) else None)
                ) or meta_parser.meta_tags.get("og:site_name")
                location, work_mode = _extract_jsonld_location(node)
                sal_min, sal_max, sal_curr, sal_interval = _extract_jsonld_salary(
                    node.get("baseSalary")
                )
                return CollectedExternalJob(
                    collection_method="jsonld",
                    title=str(node.get("title") or "").strip() or None,
                    company_name=company_name or None,
                    location=location,
                    work_mode=work_mode,
                    published_at=str(node.get("datePosted") or "").strip() or None,
                    apply_url=final_url,
                    description_md=desc_md,
                    salary_min=sal_min,
                    salary_max=sal_max,
                    salary_currency=sal_curr,
                    salary_interval=sal_interval,
                    hiring_models=_map_employment_types(node.get("employmentType")),
                    warnings=warnings,
                )

        # 2b. Fallback OpenGraph / meta description / body text
        og_desc = (
            meta_parser.meta_tags.get("og:description")
            or meta_parser.meta_tags.get("description")
            or ""
        ).strip()
        effective_desc = body_markdown if len(body_markdown) >= len(og_desc) else og_desc
        if len(effective_desc) < MIN_AUTO_DESCRIPTION_CHARS:
            raise CollectorNeedsManualError(
                f"Página sem JobPosting JSON-LD e descrição útil < {MIN_AUTO_DESCRIPTION_CHARS} "
                f"caracteres (possível SPA/login) em {final_url}. Use --jd-file ou --jd-stdin."
            )

        og_title = (
            meta_parser.meta_tags.get("og:title") or meta_parser.title_text or ""
        ).strip() or None
        og_site = (meta_parser.meta_tags.get("og:site_name") or "").strip() or None
        warnings.append("Coletado via fallback OpenGraph/HTML sem schema JobPosting.")

        return CollectedExternalJob(
            collection_method="opengraph",
            title=og_title,
            company_name=og_site,
            apply_url=final_url,
            description_md=effective_desc,
            warnings=warnings,
        )


# ---------------------------------------------------------------------------
# Extração Determinística Tier 1 de Skills (0 tokens LLM) e Merge
# ---------------------------------------------------------------------------


def _build_skill_alias_map(catalog_meta: CatalogMeta) -> dict[str, set[str]]:
    """Mapeia cada slug oficial de `/meta` aos seus termos de busca."""
    official_slugs = catalog_meta.skill_slugs
    alias_map: dict[str, set[str]] = {slug: {slug} for slug in official_slugs}

    for slug, syns in catalog_meta.skill_synonyms.items():
        if slug in alias_map:
            for syn in syns:
                if syn.strip():
                    alias_map[slug].add(syn.strip())

    for raw_term, canonical_slug in _LEXICAL_SYNONYMS.items():
        if canonical_slug in alias_map:
            alias_map[canonical_slug].add(raw_term)

    return alias_map


def _match_short_or_ambiguous_slug(slug: str, text: str) -> bool:
    if slug == "go":
        if re.search(r"(?<![A-Za-z0-9_])golang(?![A-Za-z0-9_])", text, re.IGNORECASE):
            return True
        for match in re.finditer(
            r"(?<![A-Za-z0-9_+#.])Go(?![A-Za-z0-9_+#]|\.[A-Za-z0-9_])", text
        ):
            start, end = match.span()
            before_words = re.findall(r"[A-Za-z']+", text[max(0, start - 24) : start])
            after_words = re.findall(r"[A-Za-z']+", text[end : min(len(text), end + 24)])
            prev_tok = before_words[-1].lower() if before_words else ""
            next_tok = after_words[0].lower() if after_words else ""
            if prev_tok in _GO_PHRASE_BLACKLIST_BEFORE or next_tok in _GO_PHRASE_BLACKLIST_AFTER:
                continue
            return True
        return False

    if slug == "c":
        if re.search(
            r"(?<![A-Za-z0-9_+#])C/C\+\+(?![A-Za-z0-9_+#])"
            r"|(?<![A-Za-z0-9_+#])C\+\+/C(?![A-Za-z0-9_+#])"
            r"|(?<![A-Za-z0-9_])(?:language\s+C|C\s+programming|linguagem\s+C)(?![A-Za-z0-9_])",
            text,
        ):
            return True
        if re.search(
            r"(?:Python|Go|Golang|Rust|Java|C\+\+),\s*C(?![A-Za-z0-9_+#])"
            r"|(?<![A-Za-z0-9_+#])C,\s*(?:C\+\+|Rust|Go|Golang|Python|Assembly)\b",
            text,
        ):
            return True
        return False

    if slug == "r":
        return bool(
            re.search(
                r"(?:Python|SQL|SAS|Julia),\s*R(?![A-Za-z0-9_+#])"
                r"|(?<![A-Za-z0-9_+#])R,\s*(?:Python|SQL|SAS|Julia)\b"
                r"|(?<![A-Za-z0-9_])(?:R/Python|Python/R|R\s+programming)(?![A-Za-z0-9_])",
                text,
            )
        )

    if slug == "ios":
        return bool(re.search(r"(?<![A-Za-z0-9_])iOS(?![A-Za-z0-9_])", text))

    if slug == "sre":
        return bool(
            re.search(r"(?<![A-Za-z0-9_])SRE(?![A-Za-z0-9_])", text)
            or re.search(r"\bsite\s+reliability\b", text, re.IGNORECASE)
        )

    if slug == "llm":
        return bool(
            re.search(r"(?<![A-Za-z0-9_])LLMs?(?![A-Za-z0-9_])", text)
            or re.search(r"\blarge\s+language\s+models?\b", text, re.IGNORECASE)
        )

    if slug == "sql":
        return bool(re.search(r"(?<![A-Za-z0-9_])SQL(?![A-Za-z0-9_])", text))

    if slug in ("ai", "ml", "qa", "ui", "ux"):
        upper_tok = slug.upper()
        if re.search(rf"(?<![A-Za-z0-9_]){upper_tok}(?![A-Za-z0-9_])", text):
            return True
        full_phrases = {
            "ai": r"\bartificial\s+intelligence\b",
            "ml": r"\bmachine\s+learning\b",
            "qa": r"\bquality\s+assurance\b",
        }
        pat = full_phrases.get(slug)
        return bool(pat and re.search(pat, text, re.IGNORECASE))

    return False


def _normalize_markdown_for_skill_matching(text: str) -> str:
    """Remove sintaxe Markdown superficial apenas para matching lexical sem mutar o texto salvo."""
    cleaned = re.sub(r"<!--.*?-->", " ", text, flags=re.DOTALL)
    cleaned = re.sub(r"!\[([^\]]*)\]\([^)]*\)", r"\1", cleaned)
    cleaned = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", cleaned)
    cleaned = re.sub(r"(?<!\w)__(?=\S)(.+?)(?<=\S)__(?!\w)", r"\1", cleaned)
    cleaned = re.sub(r"(?<!\w)_(?=\S)(.+?)(?<=\S)_(?!\w)", r"\1", cleaned)
    cleaned = re.sub(r"\*\*(?=\S)(.+?)(?<=\S)\*\*", r"\1", cleaned)
    cleaned = re.sub(r"\*(?=\S)(.+?)(?<=\S)\*", r"\1", cleaned)
    cleaned = re.sub(
        r"^[ \t]*```+[ \t]*([A-Za-z0-9_+.-]*)[ \t]*$",
        r" \1 ",
        cleaned,
        flags=re.MULTILINE,
    )
    cleaned = re.sub(r"`+([^`\n]+)`+", r"\1", cleaned)
    return cleaned


def extract_tier1_skills(text: str, catalog_meta: CatalogMeta) -> list[str]:
    """Extrai *slugs* oficiais de `skills` deterministicamente (`0` tokens LLM)."""
    if not text or not text.strip():
        return []

    normalized_text = _normalize_markdown_for_skill_matching(text)
    alias_map = _build_skill_alias_map(catalog_meta)
    matched: list[str] = []

    for slug in sorted(alias_map):
        if slug in _SHORT_OR_AMBIGUOUS_SLUGS:
            if _match_short_or_ambiguous_slug(slug, normalized_text):
                matched.append(slug)
            continue

        terms = alias_map[slug]
        found = False
        for term in terms:
            cleaned = term.strip()
            if not cleaned:
                continue
            # Tokens com pontos/hífens ou múltiplos termos aceitam espaços/hífens flexíveis
            escaped = re.escape(cleaned).replace(r"\-", r"[\s-]+")
            pattern = (
                rf"(?<![A-Za-z0-9_+#.]){escaped}"
                r"(?![A-Za-z0-9_+#]|\.[A-Za-z0-9_])"
            )
            if re.search(pattern, normalized_text, re.IGNORECASE):
                found = True
                break
        if found:
            matched.append(slug)

    return matched


def validate_manual_jd_file_path(jd_file: Path) -> None:
    """Valida que `--jd-file` aponta para um arquivo Markdown (`.md` ou `.markdown`)."""
    if jd_file.suffix.lower() not in ALLOWED_MANUAL_JD_EXTENSIONS:
        allowed = ", ".join(sorted(ALLOWED_MANUAL_JD_EXTENSIONS, key=len))
        raise ValueError(
            f"Arquivo de descrição manual inválido ({jd_file.name!r}): "
            f"use arquivo Markdown com extensão {allowed}."
        )


def _pick_frontmatter_str(meta: Mapping[str, Any], *keys: str) -> str | None:
    for key in keys:
        val = meta.get(key)
        if val is None:
            continue
        if isinstance(val, str):
            cleaned = strip_nul_bytes(val).strip()
            if cleaned:
                return cleaned
    return None


def _pick_frontmatter_scalar_str(meta: Mapping[str, Any], *keys: str) -> str | None:
    for key in keys:
        val = meta.get(key)
        if val is None or isinstance(val, bool):
            continue
        if isinstance(val, str):
            cleaned = strip_nul_bytes(val).strip()
            if cleaned:
                return cleaned
        elif isinstance(val, int | float):
            return str(val)
    return None


def _pick_frontmatter_published_at(meta: Mapping[str, Any]) -> str | None:
    val = meta.get("published_at")
    if val is None:
        return None
    if isinstance(val, datetime | date):
        return val.isoformat()
    if isinstance(val, str):
        cleaned = strip_nul_bytes(val).strip()
        return cleaned or None
    return None


def _pick_frontmatter_hiring_models(meta: Mapping[str, Any]) -> list[str]:
    for key in ("modelo", "hiring_models", "contrato"):
        if key not in meta or meta[key] is None:
            continue
        raw_val = meta[key]
        if isinstance(raw_val, str):
            cleaned = strip_nul_bytes(raw_val).strip()
            return parse_hiring_models_override(cleaned) if cleaned else []
        if isinstance(raw_val, list):
            items: list[str] = []
            for item in raw_val:
                if not isinstance(item, str):
                    raise ValueError(
                        f"Campo '{key}' no frontmatter YAML deve conter strings válidas."
                    )
                cleaned_item = strip_nul_bytes(item).strip()
                if cleaned_item:
                    items.append(cleaned_item)
            return parse_hiring_models_override(",".join(items)) if items else []
        raise ValueError(
            f"Campo '{key}' no frontmatter YAML deve ser texto CSV ou lista de strings."
        )
    return []


def parse_manual_markdown_jd(raw_content: str) -> CollectedExternalJob:
    """Interpreta descrição manual em Markdown UTF-8 com frontmatter YAML opcional."""
    normalized = strip_nul_bytes(raw_content)
    if normalized.startswith("\ufeff"):
        normalized = normalized[1:]
    normalized = normalized.replace("\r\n", "\n").replace("\r", "\n")

    frontmatter_meta: dict[str, Any] = {}
    body_raw = normalized

    opening = re.match(r"^---[ \t]*\n", normalized)
    if opening is not None:
        rest = normalized[opening.end() :]
        closing = re.search(r"^(?:---|\.\.\.)[ \t]*(?:\n|\Z)", rest, re.MULTILINE)
        if closing is not None:
            yaml_block = rest[: closing.start()]
            body_raw = rest[closing.end() :]
            try:
                parsed_yaml = yaml.safe_load(yaml_block)
            except yaml.YAMLError as exc:
                raise ValueError(
                    f"Frontmatter YAML inválido no arquivo Markdown: {exc}"
                ) from exc
            if parsed_yaml is not None:
                if not isinstance(parsed_yaml, Mapping):
                    raise ValueError(
                        "Frontmatter YAML no arquivo Markdown deve ser um mapeamento chave-valor."
                    )
                frontmatter_meta = {
                    str(k).strip().lower(): v for k, v in parsed_yaml.items() if k is not None
                }

    body = body_raw.strip()
    if not body:
        raise ValueError("Descrição manual vazia após remoção de espaços.")

    return CollectedExternalJob(
        collection_method="manual",
        title=_pick_frontmatter_str(frontmatter_meta, "title", "cargo"),
        company_name=_pick_frontmatter_str(frontmatter_meta, "company", "empresa"),
        location=_pick_frontmatter_str(frontmatter_meta, "local", "location"),
        work_mode=_pick_frontmatter_str(frontmatter_meta, "work_mode", "modalidade"),
        seniority=_pick_frontmatter_str(frontmatter_meta, "seniority", "senioridade"),
        published_at=_pick_frontmatter_published_at(frontmatter_meta),
        apply_url=_pick_frontmatter_str(frontmatter_meta, "apply_url", "link", "url"),
        description_md=body,
        salary_raw=_pick_frontmatter_scalar_str(frontmatter_meta, "salario", "salary"),
        hiring_models=_pick_frontmatter_hiring_models(frontmatter_meta),
    )


@dataclass(frozen=True, slots=True)
class NormalizedEnrichment:
    """Pacote pronto para persistência atômica no SQLite após merge com precedência."""

    raw_payload: dict[str, Any]
    collection_method: CollectionMethod
    salary_info: SalaryInfo
    hiring_models: tuple[str, ...]
    apply_url: str | None
    published_at: str | None
    salary_raw: str | None
    title: str | None
    company: str | None
    warnings: tuple[str, ...]


def parse_hiring_models_override(raw_modelo: str) -> list[str]:
    """Valida e normaliza `--modelo` CSV contra valores permitidos."""
    tokens = [tok.strip().lower() for tok in raw_modelo.split(",") if tok.strip()]
    if not tokens:
        raise ValueError("O parâmetro '--modelo' não pode ser vazio.")
    invalid = [tok for tok in tokens if tok not in ALLOWED_HIRING_MODELS]
    if invalid:
        raise ValueError(
            f"Modelo contratual inválido em '--modelo': {invalid!r} "
            f"(permitidos: {sorted(ALLOWED_HIRING_MODELS)!r})."
        )
    return list(dict.fromkeys(tokens))


def normalize_enriched_job(
    *,
    job_slug: str,
    external_id: str,
    remote_company: str,
    remote_title: str,
    remote_link: str | None,
    existing_raw_payload: Mapping[str, Any],
    collected: CollectedExternalJob,
    catalog_meta: CatalogMeta,
    local_override: str | None = None,
    modelo_override: str | None = None,
    salario_override: str | None = None,
    seniority_override: str | None = None,
    collected_at: str | None = None,
) -> NormalizedEnrichment:
    """Aplica precedência de merge (CLI > Rebase > Coleta > Inferência) e monta `raw_payload`."""
    effective_ts = collected_at or _utc_now().isoformat()
    warnings = list(collected.warnings)

    canonical_company = strip_nul_bytes(remote_company).strip() or (
        strip_nul_bytes(collected.company_name or "").strip()
    )
    canonical_title = strip_nul_bytes(remote_title).strip() or (
        strip_nul_bytes(collected.title or "").strip()
    )
    effective_apply_url = (
        strip_nul_bytes(remote_link).strip()
        if remote_link and remote_link.strip()
        else (strip_nul_bytes(collected.apply_url or "").strip() or "")
    )
    effective_location = (
        strip_nul_bytes(local_override).strip()
        if local_override is not None and local_override.strip()
        else (collected.location or "")
    )
    effective_seniority = (
        strip_nul_bytes(seniority_override).strip()
        if seniority_override is not None and seniority_override.strip()
        else collected.seniority
    )
    if not effective_seniority and canonical_title:
        lower_t = canonical_title.lower()
        if re.search(r"\b(?:staff|principal|architect)\b", lower_t):
            effective_seniority = "staff"
        elif re.search(r"\b(?:senior|sênior|sr\.?)\b", lower_t):
            effective_seniority = "sênior"
        elif re.search(r"\b(?:pleno|mid-?level)\b", lower_t):
            effective_seniority = "pleno"
        elif re.search(r"\b(?:junior|júnior|jr\.?)\b", lower_t):
            effective_seniority = "júnior"

    effective_work_mode = collected.work_mode
    if not effective_work_mode and effective_location:
        if "remote" in effective_location.lower() or "remoto" in effective_location.lower():
            effective_work_mode = "remote"

    # Hiring models: override CLI > coleta > inferência sobre descrição > ["nao-informado"]
    if modelo_override is not None:
        hiring_models = parse_hiring_models_override(modelo_override)
    else:
        collected_models = [
            m.strip().lower()
            for m in collected.hiring_models
            if m.strip().lower() in ALLOWED_HIRING_MODELS
        ]
        if collected_models:
            hiring_models = list(dict.fromkeys(collected_models))
        else:
            inferred_model = infer_contract_model(
                {
                    "title": canonical_title,
                    "description": collected.description_md,
                    "location": effective_location,
                }
            )
            hiring_models = [inferred_model] if inferred_model is not None else ["nao-informado"]

    # Salário: override --salario vence sobre campos coletados estruturados (`RF-ENRICH-003`)
    salary_candidate_payload: dict[str, Any] = {
        "title": canonical_title,
        "company": {"name": canonical_company} if canonical_company else "",
        "location": effective_location,
        "apply_url": effective_apply_url,
        "hiring_models": hiring_models,
        "seniority": effective_seniority,
        "description_md": collected.description_md,
    }
    if salario_override is not None and salario_override.strip():
        salary_raw = strip_nul_bytes(salario_override).strip()
        salary_candidate_payload["salary"] = salary_raw
        salary_min = None
        salary_max = None
        salary_currency = None
        salary_interval = None
    else:
        salary_raw = collected.salary_raw
        salary_min = collected.salary_min
        salary_max = collected.salary_max
        salary_currency = collected.salary_currency
        salary_interval = collected.salary_interval
        if salary_raw:
            salary_candidate_payload["salary"] = salary_raw
        if salary_min is not None:
            salary_candidate_payload["salary_min"] = salary_min
        if salary_max is not None:
            salary_candidate_payload["salary_max"] = salary_max
        if salary_currency:
            salary_candidate_payload["salary_currency"] = salary_currency
        if salary_interval:
            salary_candidate_payload["salary_interval"] = salary_interval

    detected_lang = JobSpec._normalize_language(
        "pt"
        if re.search(
            r"\b(?:você|requisitos|experiência|empresa|vaga|remoto|benefícios)\b",
            f"{canonical_title} {collected.description_md[:500]}",
            re.IGNORECASE,
        )
        else "en"
    )
    salary_info = resolve_job_salary(
        salary_candidate_payload,
        detected_language=str(detected_lang),
    )

    skills_text = f"{canonical_title}\n{collected.description_md}"
    extracted_skills = extract_tier1_skills(skills_text, catalog_meta)

    remote_block = existing_raw_payload.get("_remote")
    if not isinstance(remote_block, Mapping):
        remote_block = {}

    raw_payload: dict[str, Any] = {
        "slug": job_slug,
        "source": "rebase_external",
        "external_id": external_id,
        "collection_method": collected.collection_method,
        "collected_at": effective_ts,
        "title": canonical_title,
        "company": {
            "name": canonical_company,
            "slug": re.sub(r"[^a-z0-9]+", "-", canonical_company.lower()).strip("-") or "external",
        },
        "seniority": effective_seniority,
        "location": effective_location or None,
        "work_mode": effective_work_mode,
        "hiring_models": hiring_models,
        "salary": salary_raw,
        "salary_min": salary_min,
        "salary_max": salary_max,
        "salary_currency": salary_currency,
        "salary_interval": salary_interval,
        "published_at": collected.published_at,
        "apply_url": effective_apply_url,
        "skills": extracted_skills,
        "skills_principais": [],
        "skills_diferenciais": [],
        "description_md": strip_nul_bytes(collected.description_md),
        "_remote": dict(remote_block),
        "_enrichment_warnings": warnings,
    }

    return NormalizedEnrichment(
        raw_payload=raw_payload,
        collection_method=collected.collection_method,
        salary_info=salary_info,
        hiring_models=tuple(hiring_models),
        apply_url=effective_apply_url or None,
        published_at=collected.published_at,
        salary_raw=salary_raw,
        title=canonical_title or None,
        company=canonical_company or None,
        warnings=tuple(warnings),
    )
