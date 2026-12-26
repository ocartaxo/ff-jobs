"""Extração, normalização mensal e estimativa calibrada de faixa salarial (`SalaryInfo`).

Pipeline estritamente isolado de `CVData`, `render.py` e PDF:
1. Camada A (`source="announced"`): extrai e converte deterministicamente salários anunciados
   (anual ÷ 12, hora × 168h, dia × 21d, mensal × 1) filtrando armadilhas de benefícios/stipends.
2. Camada B (`source="estimated"`): estima faixa mensal calibrada por país/moeda da empresa,
   senioridade e modelo contratual (`clt`, `pj`, `eor`) exclusivamente quando ausente no anúncio.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from typing import Any, Final, Literal

from ff_jobs.schemas import ISO_4217_CURRENCIES, SalaryInfo, SalaryPeriod

HOURS_PER_MONTH: Final[float] = 168.0
DAYS_PER_MONTH: Final[float] = 21.0

ContractModel = Literal["clt", "pj", "eor"]
SeniorityTier = Literal["junior", "mid", "senior", "lead", "staff"]

_PERIOD_FACTORS: Final[dict[SalaryPeriod, float]] = {
    "monthly": 1.0,
    "yearly": 1.0 / 12.0,
    "hourly": HOURS_PER_MONTH,
    "daily": DAYS_PER_MONTH,
}

# Piso e teto mensais plausíveis para engenharia de software por moeda ISO-4217
_MONTHLY_SANITY_BOUNDS: Final[dict[str, tuple[float, float]]] = {
    "BRL": (1_800.0, 250_000.0),
    "USD": (800.0, 120_000.0),
    "EUR": (800.0, 100_000.0),
    "GBP": (800.0, 95_000.0),
    "CAD": (1_100.0, 130_000.0),
    "AUD": (1_200.0, 140_000.0),
    "CHF": (1_000.0, 110_000.0),
}
_DEFAULT_MONTHLY_BOUNDS: Final[tuple[float, float]] = (800.0, 150_000.0)

# Limiar acima do qual um valor sem periodicidade explícita é tratado como anual
_IMPLICIT_YEARLY_THRESHOLD: Final[dict[str, float]] = {
    "BRL": 80_000.0,
    "USD": 30_000.0,
    "EUR": 28_000.0,
    "GBP": 25_000.0,
    "CAD": 35_000.0,
    "AUD": 38_000.0,
    "CHF": 32_000.0,
}

# Palavras-chave que denunciam benefícios, stipends ou métricas de funding (não salário base)
_BENEFIT_OR_FUNDING_NOISE_RE: Final[re.Pattern[str]] = re.compile(
    r"\b(?:"
    r"stipend|allowance|reimbursement|equipment|home[\s-]?office|wellness|gym|"
    r"fitness|internet|co-?working|learning\s+budget|education\s+budget|"
    r"conference\s+budget|book\s+budget|referral\s+bonus|sign-?on|signing\s+bonus|"
    r"series\s+[a-f]|funding|raised|valuation|arr|revenue|customers|users|"
    r"million|billion|trillion|milh[õo]es|bilh[õo]es|"
    r"aux[íi]lio|vale[\s-]?(?:refei[çc][ãa]o|alimenta[çc][ãa]o|cultura)|"
    r"ajuda\s+de\s+custo|b[ôo]nus\s+de\s+indica[çc][ãa]o"
    r")\b",
    re.IGNORECASE,
)

_PREFIX_SALARY_RE: Final[re.Pattern[str]] = re.compile(
    r"(?<![A-Za-z0-9_])"
    r"(?P<curr>US\$|USD|R\$|BRL|CA\$|CAD|A\$|AUD|CHF|EUR|GBP|€|£|\$)"
    r"\s*(?P<n1>\d[\d.,]*)\s*(?P<u1>k|mil\b)?"
    r"(?:\s*(?:[-–—~]|\bto\b|\band\b|\bat[ée]\b|\ba\b)\s*"
    r"(?:(?P<curr2>US\$|USD|R\$|BRL|CA\$|CAD|A\$|AUD|CHF|EUR|GBP|€|£|\$)\s*)?"
    r"(?P<n2>\d[\d.,]*)\s*(?P<u2>k|mil\b)?)?"
    r"(?P<per>\s*(?:/|\bper\s+|\bpor\s+|\ba\s+|\ban\s+|\bao\s+)?"
    r"\s*(?:year|yr|yrs|annum|annual|annually|p\.?a\.?|ano|anual|"
    r"month|mo|mos|monthly|m[êe]s|mensal|mensais|"
    r"hour|hr|hrs|hourly|h\b|hora|horas|"
    r"day|daily|dia|di[áa]rio)\b)?",
    re.IGNORECASE,
)

_SUFFIX_SALARY_RE: Final[re.Pattern[str]] = re.compile(
    r"(?<![A-Za-z0-9_])"
    r"(?P<n1>\d[\d.,]*)\s*(?P<u1>k|mil\b)?"
    r"(?:\s*(?:[-–—~]|\bto\b|\bat[ée]\b|\ba\b)\s*"
    r"(?P<n2>\d[\d.,]*)\s*(?P<u2>k|mil\b)?)?"
    r"(?P<per1>\s*(?:/|\bper\s+|\bpor\s+)?\s*"
    r"(?:year|yr|annum|annual|p\.?a\.?|ano|anual|month|mo|monthly|m[êe]s|mensal|"
    r"hour|hr|hourly|hora|horas|day|daily|dia))?"
    r"\s+(?P<curr>USD|BRL|EUR|GBP|CAD|AUD|CHF)\b"
    r"(?P<per2>\s*(?:/|\bper\s+|\bpor\s+)?\s*"
    r"(?:year|yr|annum|annual|p\.?a\.?|ano|anual|month|mo|monthly|m[êe]s|mensal|mensais|"
    r"hour|hr|hourly|h\b|hora|horas|day|daily|dia)\b)?",
    re.IGNORECASE,
)

_COUNTRY_TO_CURRENCY: Final[dict[str, str]] = {
    "BR": "BRL",
    "US": "USD",
    "CA": "CAD",
    "AU": "AUD",
    "GB": "GBP",
    "CH": "CHF",
    "DE": "EUR",
    "PT": "EUR",
    "ES": "EUR",
    "NL": "EUR",
    "FR": "EUR",
    "IE": "EUR",
    "IT": "EUR",
    "AT": "EUR",
    "BE": "EUR",
    "FI": "EUR",
    "EU": "EUR",
    "SE": "SEK",
    "NO": "NOK",
    "DK": "DKK",
    "PL": "PLN",
    "MX": "MXN",
    "SG": "SGD",
    "IL": "ILS",
}

_COUNTRY_ALIASES: Final[dict[str, str]] = {
    "brazil": "BR",
    "brasil": "BR",
    "br": "BR",
    "united states": "US",
    "united states of america": "US",
    "usa": "US",
    "u.s.": "US",
    "u.s.a.": "US",
    "us": "US",
    "canada": "CA",
    "canadá": "CA",
    "ca": "CA",
    "united kingdom": "GB",
    "uk": "GB",
    "gb": "GB",
    "great britain": "GB",
    "england": "GB",
    "germany": "DE",
    "deutschland": "DE",
    "alemanha": "DE",
    "de": "DE",
    "portugal": "PT",
    "pt": "PT",
    "spain": "ES",
    "españa": "ES",
    "espanha": "ES",
    "es": "ES",
    "netherlands": "NL",
    "the netherlands": "NL",
    "holanda": "NL",
    "nl": "NL",
    "france": "FR",
    "frança": "FR",
    "fr": "FR",
    "ireland": "IE",
    "irlanda": "IE",
    "ie": "IE",
    "italy": "IT",
    "itália": "IT",
    "it": "IT",
    "switzerland": "CH",
    "suíça": "CH",
    "ch": "CH",
    "australia": "AU",
    "austrália": "AU",
    "au": "AU",
    "europe": "EU",
    "european union": "EU",
    "eu": "EU",
}

# Tabelas mensais calibradas para Camada B (`source="estimated"`): (min_mensal, max_mensal)
_ESTIMATED_MONTHLY_BASELINES: Final[dict[str, dict[SeniorityTier, tuple[float, float]]]] = {
    "BRL": {
        "junior": (5_500.0, 8_000.0),
        "mid": (9_000.0, 13_000.0),
        "senior": (15_000.0, 21_000.0),
        "lead": (19_000.0, 26_000.0),
        "staff": (22_000.0, 30_000.0),
    },
    "USD": {
        "junior": (2_500.0, 3_800.0),
        "mid": (4_000.0, 5_800.0),
        "senior": (5_800.0, 8_500.0),
        "lead": (7_200.0, 10_200.0),
        "staff": (8_000.0, 11_800.0),
    },
    "EUR": {
        "junior": (2_300.0, 3_400.0),
        "mid": (3_600.0, 5_200.0),
        "senior": (5_200.0, 7_500.0),
        "lead": (6_400.0, 8_800.0),
        "staff": (7_000.0, 10_000.0),
    },
    "GBP": {
        "junior": (2_100.0, 3_100.0),
        "mid": (3_300.0, 4_800.0),
        "senior": (4_800.0, 6_800.0),
        "lead": (5_800.0, 8_000.0),
        "staff": (6_500.0, 9_200.0),
    },
    "CAD": {
        "junior": (3_400.0, 4_800.0),
        "mid": (5_200.0, 7_400.0),
        "senior": (7_500.0, 10_500.0),
        "lead": (9_000.0, 12_500.0),
        "staff": (10_000.0, 14_000.0),
    },
    "AUD": {
        "junior": (3_800.0, 5_400.0),
        "mid": (5_800.0, 8_200.0),
        "senior": (8_200.0, 11_500.0),
        "lead": (9_800.0, 13_600.0),
        "staff": (11_000.0, 15_200.0),
    },
    "CHF": {
        "junior": (3_500.0, 4_900.0),
        "mid": (5_200.0, 7_200.0),
        "senior": (7_200.0, 9_800.0),
        "lead": (8_500.0, 11_500.0),
        "staff": (9_500.0, 13_000.0),
    },
}

_BR_DOMESTIC_ATS_HINTS: Final[tuple[str, ...]] = (
    "gupy.io",
    "inhire.com.br",
    "solides.com.br",
    "kenoby.com",
    ".com.br",
)

_HIGH_DEMAND_SPECIALTIES_RE: Final[re.Pattern[str]] = re.compile(
    r"\b(?:mlops|machine\s+learning|ai\s+engineer|llm|security|staff|principal|"
    r"distributed\s+systems|sistemas\s+distribu[íi]dos|platform\s+engineer|data\s+architect)\b",
    re.IGNORECASE,
)


def _extract_company_name_and_country(job_payload: Mapping[str, Any]) -> tuple[str, str | None]:
    company_raw = job_payload.get("company")
    company_name = ""
    explicit_country: str | None = None
    if isinstance(company_raw, Mapping):
        company_name = str(company_raw.get("name") or "").strip()
        raw_c = company_raw.get("country") or company_raw.get("hq_country")
        if isinstance(raw_c, str) and raw_c.strip():
            explicit_country = raw_c.strip()
    elif isinstance(company_raw, str):
        company_name = company_raw.strip()

    for top_key in ("company_country", "hq_country", "country"):
        val = job_payload.get(top_key)
        if isinstance(val, str) and val.strip() and explicit_country is None:
            explicit_country = val.strip()
    return company_name, explicit_country


def infer_contract_model(job_payload: Mapping[str, Any]) -> ContractModel | None:
    """Identifica o regime contratual predominante (`clt`, `pj` ou `eor`)."""
    raw_models = job_payload.get("hiring_models")
    models: list[str] = []
    if isinstance(raw_models, Sequence) and not isinstance(raw_models, str):
        models = [str(m).strip().lower() for m in raw_models if str(m).strip()]

    if "clt" in models and "pj" not in models and "eor" not in models:
        return "clt"
    if "pj" in models:
        return "pj"
    if "eor" in models:
        return "eor"
    if "clt" in models:
        return "clt"

    text = f"{job_payload.get('title') or ''}\n{job_payload.get('description') or ''}"
    if re.search(r"\bregime\s+CLT\b|\bcontrata[çc][ãa]o\s+CLT\b|\bCLT\b", text, re.IGNORECASE):
        return "clt"
    if re.search(r"\bEOR\b|\bDeel\b|\bRemote\.com\b", text, re.IGNORECASE):
        return "eor"
    if re.search(r"\bPJ\b|\bcontractor\b|\bB2B\b", text, re.IGNORECASE):
        return "pj"
    return None


def infer_seniority_tier(job_payload: Mapping[str, Any]) -> SeniorityTier:
    """Classifica senioridade em `junior`, `mid`, `senior`, `lead` ou `staff`."""
    raw_sen = str(job_payload.get("seniority") or "").strip().lower()
    title = str(job_payload.get("title") or "").strip().lower()
    combined = f"{raw_sen} {title}"

    if re.search(
        r"\b(?:staff|principal|distinguished|architect|arquiteto|especialista)\b",
        combined,
    ):
        return "staff"
    if re.search(
        r"\b(?:tech\s+lead|team\s+lead|lead|manager|head|lideran[çc]a|coordenador|gerente)\b",
        combined,
    ):
        return "lead"
    if re.search(r"\b(?:senior|s[êe]nior|sr\.?)\b", combined):
        return "senior"
    if re.search(r"\b(?:junior|j[úu]nior|jr\.?|entry|intern|est[áa]gio|associate)\b", combined):
        return "junior"
    return "mid"


def infer_company_country_and_currency(
    job_payload: Mapping[str, Any],
    *,
    detected_language: str | None = None,
    contract_model: ContractModel | None = None,
) -> tuple[str, str]:
    """Infere deterministicamente `(country_code, iso_4217_currency)` do país da empresa."""
    company_name, explicit_country = _extract_company_name_and_country(job_payload)
    if explicit_country:
        mapped = _COUNTRY_ALIASES.get(explicit_country.lower())
        if mapped and mapped in _COUNTRY_TO_CURRENCY:
            return mapped, _COUNTRY_TO_CURRENCY[mapped]

    resolved_contract = (
        contract_model if contract_model is not None else infer_contract_model(job_payload)
    )
    apply_url = str(job_payload.get("apply_url") or "").lower()
    location = str(job_payload.get("location") or "").strip()
    title = str(job_payload.get("title") or "").strip()
    desc = str(job_payload.get("description") or job_payload.get("description_md") or "").strip()
    intro = f"{company_name}\n{title}\n{desc[:900]}"

    # 1. Regime CLT ou ATS/domínio corporativo inequivocamente doméstico brasileiro
    if resolved_contract == "clt":
        return "BR", "BRL"
    if any(hint in apply_url for hint in _BR_DOMESTIC_ATS_HINTS):
        return "BR", "BRL"

    # 2. Pistas explícitas de sede corporativa (HQ) ou sufixo societário europeu/britânico/canadense
    hq_patterns: tuple[tuple[str, str], ...] = (
        (
            r"\bGmbH\b|\b(?:headquartered|based)\s+in\s+(?:Berlin|Munich|Hamburg|Frankfurt|Germany)\b"
            r"|\bGerman\s+(?:company|startup|scale-?up)\b|\bsede\s+na\s+Alemanha\b",
            "DE",
        ),
        (
            r"\b(?:headquartered|based)\s+in\s+(?:London|Manchester|Edinburgh|UK|United\s+Kingdom)\b"
            r"|\bUK-based\b|\bBritish\s+company\b|\.co\.uk\b",
            "GB",
        ),
        (
            r"\b(?:headquartered|based)\s+in\s+(?:Toronto|Vancouver|Montreal|Ottawa|Canada)\b"
            r"|\bCanadian\s+company\b|\.ca/",
            "CA",
        ),
        (
            r"\b(?:headquartered|based)\s+in\s+(?:Amsterdam|Rotterdam|Netherlands)\b"
            r"|\bDutch\s+company\b|\bB\.V\.\b",
            "NL",
        ),
        (
            r"\b(?:headquartered|based)\s+in\s+(?:Lisbon|Lisboa|Porto|Portugal)\b"
            r"|\bsede\s+em\s+(?:Lisboa|Porto|Portugal)\b",
            "PT",
        ),
        (
            r"\b(?:headquartered|based)\s+in\s+(?:Madrid|Barcelona|Spain)\b",
            "ES",
        ),
        (
            r"\b(?:headquartered|based)\s+in\s+(?:Paris|France)\b|\bFrench\s+company\b",
            "FR",
        ),
        (
            r"\b(?:headquartered|based)\s+in\s+(?:Zurich|Zürich|Geneva|Switzerland)\b",
            "CH",
        ),
        (
            r"\b(?:headquartered|based)\s+in\s+(?:Sydney|Melbourne|Australia)\b"
            r"|\bAustralian\s+company\b",
            "AU",
        ),
        (
            r"\b(?:headquartered|based)\s+in\s+(?:Dublin|Ireland)\b",
            "IE",
        ),
    )
    for pattern, country_code in hq_patterns:
        if re.search(pattern, f"{intro}\n{apply_url}", re.IGNORECASE):
            return country_code, _COUNTRY_TO_CURRENCY[country_code]

    # 3. Se localização única for país europeu/canadense/australiano/britânico explícito
    if ";" not in location and "," not in location and location.lower() in _COUNTRY_ALIASES:
        loc_code = _COUNTRY_ALIASES[location.lower()]
        # No catálogo Rebase (`hires_in_brazil="yes"`), `location="Brazil"` indica onde contrata,
        # não a sede estrangeira; fora do Rebase internacional, `Brazil` em PT indica BR/BRL.
        if loc_code != "BR":
            return loc_code, _COUNTRY_TO_CURRENCY[loc_code]

    hires_in_brazil_rebase = str(job_payload.get("hires_in_brazil") or "").lower() == "yes"
    lang = (detected_language or "").strip().lower()
    if not lang:
        pt_hits = len(
            re.findall(
                r"\b(?:você|nossa|empresa|requisitos|experiência|desenvolvimento|vaga|remoto)\b",
                f"{title} {desc[:600]}",
                re.IGNORECASE,
            )
        )
        lang = "pt" if pt_hits >= 2 else "en"

    if not hires_in_brazil_rebase and lang == "pt":
        if re.search(
            r"\b(?:Brasil|Brazil|São\s+Paulo|Rio\s+de\s+Janeiro|Belo\s+Horizonte|"
            r"Curitiba|Florian[óo]polis|Porto\s+Alegre|Salvador|Recife|Bras[íi]lia|LTDA|S\.A\.)\b",
            f"{location}\n{intro}",
            re.IGNORECASE,
        ):
            return "BR", "BRL"

    return "US", "USD"


def _parse_localized_number(raw_digits: str, unit_token: str | None) -> float | None:
    cleaned = raw_digits.strip()
    if not cleaned:
        return None

    has_multiplier = bool(unit_token and unit_token.strip())
    if has_multiplier:
        # Com sufixo `k`/`mil` (ex.: `10.7K`, `12,5k`, `100k`), `.` ou `,` é separador decimal
        if "." in cleaned and "," in cleaned:
            if cleaned.rfind(",") > cleaned.rfind("."):
                normalized = cleaned.replace(".", "").replace(",", ".")
            else:
                normalized = cleaned.replace(",", "")
        elif "," in cleaned:
            normalized = cleaned.replace(",", ".")
        else:
            normalized = cleaned
        try:
            return float(normalized) * 1_000.0
        except ValueError:
            return None

    if "." in cleaned and "," in cleaned:
        if cleaned.rfind(",") > cleaned.rfind("."):
            # Formato PT/EU: `18.500,00`
            normalized = cleaned.replace(".", "").replace(",", ".")
        else:
            # Formato EN: `90,000.00`
            normalized = cleaned.replace(",", "")
    elif "." in cleaned:
        if re.fullmatch(r"\d{1,3}(?:\.\d{3})+", cleaned):
            normalized = cleaned.replace(".", "")
        else:
            normalized = cleaned
    elif "," in cleaned:
        if re.fullmatch(r"\d{1,3}(?:,\d{3})+", cleaned):
            normalized = cleaned.replace(",", "")
        else:
            normalized = cleaned.replace(",", ".")
    else:
        normalized = cleaned

    try:
        val = float(normalized)
    except ValueError:
        return None
    return val if val > 0 else None


def _resolve_currency_token(raw_token: str, fallback_country: str, fallback_currency: str) -> str:
    tok = raw_token.strip().upper()
    if tok in ("R$", "BRL"):
        return "BRL"
    if tok in ("US$", "USD"):
        return "USD"
    if tok in ("€", "EUR"):
        return "EUR"
    if tok in ("£", "GBP"):
        return "GBP"
    if tok in ("CA$", "CAD"):
        return "CAD"
    if tok in ("A$", "AUD"):
        return "AUD"
    if tok == "CHF":
        return "CHF"
    if tok == "$":
        if fallback_country == "CA":
            return "CAD"
        if fallback_country == "AU":
            return "AUD"
        return "USD"
    return fallback_currency if fallback_currency in ISO_4217_CURRENCIES else "USD"


def _country_consistent_with_currency(inferred_country: str, currency: str) -> str:
    expected_curr = _COUNTRY_TO_CURRENCY.get(inferred_country)
    if expected_curr == currency:
        return inferred_country
    if currency == "BRL":
        return "BR"
    if currency == "USD":
        return "US"
    if currency == "GBP":
        return "GB"
    if currency == "CAD":
        return "CA"
    if currency == "AUD":
        return "AU"
    if currency == "CHF":
        return "CH"
    if currency == "EUR":
        return inferred_country if expected_curr == "EUR" else "EU"
    return inferred_country


def _parse_period_token(raw_period: str | None) -> SalaryPeriod | None:
    if not raw_period or not raw_period.strip():
        return None
    low = raw_period.strip().lower()
    if re.search(r"\b(?:hour|hr|hrs|hourly|hora|horas)\b|/h\b|\bh\b", low):
        return "hourly"
    if re.search(r"\b(?:day|daily|dia|di[áa]rio)\b", low):
        return "daily"
    if re.search(r"\b(?:year|yr|yrs|annum|annual|annually|ano|anual)\b|p\.?a\.?", low):
        return "yearly"
    if re.search(r"\b(?:month|mo|mos|monthly|m[êe]s|mensal|mensais)\b", low):
        return "monthly"
    return None


def _infer_implicit_period(
    raw_max: float,
    currency: str,
    context_window: str,
) -> SalaryPeriod | None:
    from_context = _parse_period_token(context_window)
    if from_context is not None:
        return from_context

    yearly_threshold = _IMPLICIT_YEARLY_THRESHOLD.get(currency, 30_000.0)
    if raw_max >= yearly_threshold:
        return "yearly"

    floor_monthly, _ = _MONTHLY_SANITY_BOUNDS.get(currency, _DEFAULT_MONTHLY_BOUNDS)
    if raw_max >= floor_monthly:
        return "monthly"
    return None


def _is_plausible_monthly_range(
    monthly_min: float,
    monthly_max: float,
    currency: str,
    contract_model: ContractModel | None,
) -> bool:
    if monthly_min <= 0 or monthly_max <= 0 or monthly_min > monthly_max:
        return False
    floor, ceiling = _MONTHLY_SANITY_BOUNDS.get(currency, _DEFAULT_MONTHLY_BOUNDS)
    if monthly_min < floor or monthly_max > ceiling:
        return False
    if currency == "BRL" and contract_model == "clt" and monthly_max > 150_000.0:
        return False
    # Evita intervalos absurdos (ex.: capturar dois números desconexos com razão > 6x)
    if monthly_max / monthly_min > 6.0:
        return False
    return True


def _extract_from_structured_fields(
    job_payload: Mapping[str, Any],
    *,
    base_country: str,
    base_currency: str,
    contract_model: ContractModel | None,
) -> SalaryInfo | None:
    raw_min = job_payload.get("salary_min")
    raw_max = job_payload.get("salary_max")
    val_min = float(raw_min) if isinstance(raw_min, int | float) and raw_min > 0 else None
    val_max = float(raw_max) if isinstance(raw_max, int | float) and raw_max > 0 else None
    if val_min is None and val_max is None:
        return None

    low = val_min if val_min is not None else val_max
    high = val_max if val_max is not None else val_min
    assert low is not None and high is not None
    if low > high:
        low, high = high, low

    raw_curr = str(job_payload.get("salary_currency") or "").strip().upper()
    currency = raw_curr if raw_curr in ISO_4217_CURRENCIES else base_currency
    country = _country_consistent_with_currency(base_country, currency)

    raw_interval = str(job_payload.get("salary_interval") or "").strip()
    period = _parse_period_token(raw_interval) or _infer_implicit_period(high, currency, "")
    if period is None:
        return None

    factor = _PERIOD_FACTORS[period]
    monthly_min = round(low * factor, 2)
    monthly_max = round(high * factor, 2)
    if not _is_plausible_monthly_range(monthly_min, monthly_max, currency, contract_model):
        return None

    effective_contract = (
        None
        if (country == "BR" and contract_model == "clt" and currency != "BRL")
        else contract_model
    )
    return SalaryInfo(
        source="announced",
        country=country,
        currency=currency,
        monthly_min=monthly_min,
        monthly_max=monthly_max,
        original_period=period,
        confidence=0.98,
        rationale=f"Extraído dos campos estruturados ({currency}, {period} -> mensal).",
        hiring_model_context=effective_contract,
    )


def _extract_from_text_block(
    text: str,
    *,
    source_label: str,
    strict_context: bool,
    base_confidence: float,
    base_country: str,
    base_currency: str,
    contract_model: ContractModel | None,
) -> SalaryInfo | None:
    if not text or not text.strip():
        return None

    candidates: list[tuple[float, SalaryInfo]] = []

    for pattern, is_prefix in ((_PREFIX_SALARY_RE, True), (_SUFFIX_SALARY_RE, False)):
        for match in pattern.finditer(text):
            start, end = match.span()
            win_start = max(0, start - 55)
            win_end = min(len(text), end + 55)
            window = text[win_start:win_end]

            if strict_context and _BENEFIT_OR_FUNDING_NOISE_RE.search(window):
                # Verifica se a menção de benefício está colada a este número específico
                tight_window = text[max(0, start - 35) : min(len(text), end + 35)]
                if _BENEFIT_OR_FUNDING_NOISE_RE.search(tight_window):
                    continue

            u1 = match.group("u1")
            u2 = match.group("u2")
            n1_raw = match.group("n1")
            n2_raw = match.group("n2")

            # Herança de multiplicador em faixas como "$90 - 120k/year" ou "R$ 18 a 22 mil"
            effective_u1 = u1
            if not u1 and u2 and n2_raw:
                unscaled_1 = _parse_localized_number(n1_raw, None)
                unscaled_2 = _parse_localized_number(n2_raw, None)
                if (
                    unscaled_1 is not None
                    and unscaled_2 is not None
                    and unscaled_1 < 1_000
                    and unscaled_2 < 1_000
                    and unscaled_1 <= unscaled_2
                ):
                    effective_u1 = u2

            val1 = _parse_localized_number(n1_raw, effective_u1)
            if val1 is None:
                continue
            val2 = _parse_localized_number(n2_raw, u2) if n2_raw else val1
            if val2 is None:
                val2 = val1

            low, high = (val1, val2) if val1 <= val2 else (val2, val1)
            currency = _resolve_currency_token(
                match.group("curr"),
                base_country,
                base_currency,
            )
            country = _country_consistent_with_currency(base_country, currency)

            if is_prefix:
                explicit_period = _parse_period_token(match.group("per"))
            else:
                explicit_period = _parse_period_token(match.group("per1")) or _parse_period_token(
                    match.group("per2")
                )

            period = explicit_period or _infer_implicit_period(
                high,
                currency,
                text[max(0, start - 25) : min(len(text), end + 35)],
            )
            if period is None:
                continue

            # Guarda extra para valores horários sem `/h` colado: exige pista salarial próxima
            if period == "hourly" and explicit_period is None:
                if not re.search(
                    r"\b(?:salary|compensation|pay|rate|remunera[çc][ãa]o|sal[áa]rio|valor)\b",
                    window,
                    re.IGNORECASE,
                ):
                    continue

            factor = _PERIOD_FACTORS[period]
            monthly_min = round(low * factor, 2)
            monthly_max = round(high * factor, 2)
            if not _is_plausible_monthly_range(monthly_min, monthly_max, currency, contract_model):
                continue

            effective_contract = (
                None
                if (country == "BR" and contract_model == "clt" and currency != "BRL")
                else contract_model
            )

            score = base_confidence
            if n2_raw:
                score += 0.02  # Faixa explícita min-max tem prioridade sobre número isolado
            if explicit_period is not None:
                score += 0.02
            if re.search(
                r"\b(?:salary|compensation|remuneration|pay\s+range|ote|sal[áa]rio|faixa|remunera[çc][ãa]o)\b",
                window,
                re.IGNORECASE,
            ):
                score += 0.02
            conf = round(min(0.98, base_confidence), 2)

            period_desc = {
                "monthly": "mensal direto",
                "yearly": "anual ÷ 12",
                "hourly": f"hora × {int(HOURS_PER_MONTH)}h/mês",
                "daily": f"dia × {int(DAYS_PER_MONTH)}d/mês",
            }[period]
            matched_preview = " ".join(match.group(0).strip().split())[:64]
            rationale = f"Anunciado no {source_label} ({matched_preview!r}; {period_desc})."

            info = SalaryInfo(
                source="announced",
                country=country,
                currency=currency,
                monthly_min=monthly_min,
                monthly_max=monthly_max,
                original_period=period,
                confidence=conf,
                rationale=rationale,
                hiring_model_context=effective_contract,
            )
            candidates.append((score, info))

    if not candidates:
        return None
    candidates.sort(key=lambda item: item[0], reverse=True)
    return candidates[0][1]


def _estimate_calibrated_salary(
    job_payload: Mapping[str, Any],
    *,
    country: str,
    currency: str,
    contract_model: ContractModel | None,
) -> SalaryInfo:
    seniority = infer_seniority_tier(job_payload)
    table = _ESTIMATED_MONTHLY_BASELINES.get(currency, _ESTIMATED_MONTHLY_BASELINES["USD"])
    base_min, base_max = table[seniority]

    multiplier = 1.0
    if currency == "BRL" and contract_model == "pj":
        # Compensação PJ no Brasil embute encargos/benefícios frente à tabela base CLT
        multiplier *= 1.25
    elif currency in ("USD", "EUR", "GBP", "CAD") and contract_model == "eor":
        multiplier *= 0.94

    title_and_skills = " ".join(
        [
            str(job_payload.get("title") or ""),
            *(
                str(s)
                for s in (job_payload.get("skills_principais") or job_payload.get("skills") or [])
                if isinstance(s, str)
            ),
        ]
    )
    if _HIGH_DEMAND_SPECIALTIES_RE.search(title_and_skills):
        multiplier *= 1.08

    monthly_min = float(round((base_min * multiplier) / 100.0) * 100)
    monthly_max = float(round((base_max * multiplier) / 100.0) * 100)
    if monthly_min > monthly_max:
        monthly_min = monthly_max

    has_explicit_seniority = bool(str(job_payload.get("seniority") or "").strip())
    has_explicit_contract = contract_model is not None
    confidence = 0.58 if (has_explicit_seniority and has_explicit_contract) else (
        0.52 if (has_explicit_seniority or has_explicit_contract) else 0.45
    )

    model_label = (contract_model or "modelo não informado").upper()
    rationale = (
        f"Estimativa mensal calibrada ({country}/{currency}, nível {seniority}, {model_label}) "
        "por ausência de salário no anúncio."
    )
    return SalaryInfo(
        source="estimated",
        country=country,
        currency=currency,
        monthly_min=monthly_min,
        monthly_max=monthly_max,
        original_period="monthly",
        confidence=confidence,
        rationale=rationale,
        hiring_model_context=contract_model,
    )


def resolve_job_salary(
    job_payload: Mapping[str, Any],
    *,
    detected_language: str | None = None,
) -> SalaryInfo:
    """Executa o pipeline determinístico de 2 camadas (`announced` -> fallback `estimated`)."""
    contract_model = infer_contract_model(job_payload)
    base_country, base_currency = infer_company_country_and_currency(
        job_payload,
        detected_language=detected_language,
        contract_model=contract_model,
    )

    # Camada A1: campos numéricos estruturados
    structured = _extract_from_structured_fields(
        job_payload,
        base_country=base_country,
        base_currency=base_currency,
        contract_model=contract_model,
    )
    if structured is not None:
        return structured

    # Camada A2: campo curado `salary`, depois `title`, depois `description`/`description_md`
    raw_salary_str = str(job_payload.get("salary") or "").strip()
    if raw_salary_str:
        from_salary_field = _extract_from_text_block(
            raw_salary_str,
            source_label="campo salary",
            strict_context=False,
            base_confidence=0.96,
            base_country=base_country,
            base_currency=base_currency,
            contract_model=contract_model,
        )
        if from_salary_field is not None:
            return from_salary_field

    title_str = str(job_payload.get("title") or "").strip()
    if title_str:
        from_title = _extract_from_text_block(
            title_str,
            source_label="título da vaga",
            strict_context=False,
            base_confidence=0.92,
            base_country=base_country,
            base_currency=base_currency,
            contract_model=contract_model,
        )
        if from_title is not None:
            return from_title

    desc_str = str(
        job_payload.get("description") or job_payload.get("description_md") or ""
    ).strip()
    if desc_str:
        from_desc = _extract_from_text_block(
            desc_str,
            source_label="anúncio",
            strict_context=True,
            base_confidence=0.88,
            base_country=base_country,
            base_currency=base_currency,
            contract_model=contract_model,
        )
        if from_desc is not None:
            return from_desc

    # Camada B: estimativa calibrada apenas na ausência total de salário anunciado válido
    return _estimate_calibrated_salary(
        job_payload,
        country=base_country,
        currency=base_currency,
        contract_model=contract_model,
    )


def format_monthly_salary_values(
    *,
    currency: str | None,
    monthly_min: float | None,
    monthly_max: float | None,
    source: str | None,
    country: str | None = None,
) -> str:
    """Formata faixa mensal para exibição em Rich (`build`/`queue`) e `output/fila.md`."""
    if not currency or monthly_min is None or monthly_max is None or not source:
        return "-"

    def _fmt_num(val: float) -> str:
        return f"{round(val):,}"

    min_s = _fmt_num(monthly_min)
    max_s = _fmt_num(monthly_max)
    band = f"{currency} {min_s}/mês" if min_s == max_s else f"{currency} {min_s}–{max_s}/mês"
    src_label = "anunciado" if source == "announced" else "estimado"
    tag = f"{country}, {src_label}" if country else src_label
    return f"{band} ({tag})"


def format_salary_info(info: SalaryInfo | None) -> str:
    """Formata um `SalaryInfo` tipado usando o padrão canônico da CLI."""
    if info is None:
        return "-"
    return format_monthly_salary_values(
        currency=info.currency,
        monthly_min=info.monthly_min,
        monthly_max=info.monthly_max,
        source=info.source,
        country=info.country,
    )
