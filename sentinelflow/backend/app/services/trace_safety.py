from __future__ import annotations

import hashlib
import hmac
import json
import re
from typing import Any, Literal, cast

from app.config import get_settings

ProtectionContext = Literal["telemetry", "audit_storage", "external_llm", "export"]

PATTERNS: dict[str, re.Pattern[str]] = {
    "email": re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b"),
    "ssn": re.compile(r"\d(?<=\b\d)(?<![+\d]\d)(?<!\d\.\d)\d{2}([- .])\d{2}\1\d{4}\b(?![\d]|\.\d)"),
    "iban": re.compile(r"\b[A-Za-z]{2}\d{2}(?:[ -]?[A-Za-z0-9]){11,30}\b"),
    "ipv6": re.compile(
        r"\b(?:[A-Fa-f0-9]{1,4}:){7}[A-Fa-f0-9]{1,4}\b|\b(?:[A-Fa-f0-9]{1,4}:){1,7}:|:(?::[A-Fa-f0-9]{1,4}){1,7}\b"
    ),
    "ipv4": re.compile(
        r"\b(?:(?:25[0-5]|2[0-4][0-9]|[01]?[0-9][0-9]?)\.){3}(?:25[0-5]|2[0-4][0-9]|[01]?[0-9][0-9]?)\b"
    ),
    "card": re.compile(r"\d(?<=\b\d)(?<![+\d]\d)(?<!\d\.\d)(?:[ -]*?\d){12,18}\b(?![\d]|\.\d)"),
    "phone": re.compile(
        r"(?<![\w:+])(?:"
        r"\+\d{1,3}(?:[\s.-]?\(\d{1,4}\)|[\s.-]?\d{1,5}){2,5}"
        r"|\+\d{7,15}"
        r"|(?:\+?1[\s.-])?(?:\(\d{3}\)[\s.-]?|\d{3}[\s.-])\d{3}[\s.-]\d{4}"
        r")(?![\w:+])"
    ),
    "jwt": re.compile(r"\beyJ[a-zA-Z0-9_-]+\.[a-zA-Z0-9_-]+\.[a-zA-Z0-9_-]+\b"),
    "api_key": re.compile(
        r"\b(?:sk|pk)[-_][A-Za-z0-9_-]{12,}\b"
        r"|\b(?:sk-proj|sk-ant)-[A-Za-z0-9_-]{20,}\b"
        r"|\bAKIA[0-9A-Z]{16}\b"
        r"|\bgh[pousr]_[A-Za-z0-9]{36}\b"
        r"|\bAIza[0-9A-Za-z_-]{28,40}\b"
        r"|\bxox[baprs]-[A-Za-z0-9-]{10,}\b"
    ),
}

REDACTION_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        PATTERNS["email"],
        "[REDACTED_EMAIL]",
    ),
    (
        PATTERNS["ssn"],
        "[REDACTED_SSN]",
    ),
    (
        PATTERNS["iban"],
        "[REDACTED_IBAN]",
    ),
    (
        PATTERNS["ipv6"],
        "[REDACTED_IP]",
    ),
    (
        PATTERNS["ipv4"],
        "[REDACTED_IP]",
    ),
    (
        PATTERNS["card"],
        "[REDACTED_CARDLIKE]",
    ),
    (
        PATTERNS["phone"],
        "[REDACTED_PHONE]",
    ),
    (
        PATTERNS["jwt"],
        "[REDACTED_JWT]",
    ),
    (
        PATTERNS["api_key"],
        "[REDACTED_API_KEY]",
    ),
)

_HAS_DIGIT_RE: re.Pattern[str] = re.compile(r"\d")
_HAS_3DIGIT_RE: re.Pattern[str] = re.compile(r"\d{3}")
_HAS_SSN_CANDIDATE_RE: re.Pattern[str] = re.compile(r"\d{3}[- .]\d{2}[- .]\d{4}")
_HAS_CARD_CANDIDATE_RE: re.Pattern[str] = re.compile(r"(?:\d[ -]?){13}")
_HAS_PHONE_CANDIDATE_RE: re.Pattern[str] = re.compile(r"\+\d|\(\d{3}\)|\d{3}[\s.-]\d{3}[\s.-]\d{4}")
_HAS_IBAN_PREFIX_RE: re.Pattern[str] = re.compile(r"[A-Za-z]{2}\d{2}")
_HAS_API_KEY_PREFIX_RE: re.Pattern[str] = re.compile(
    r"(?:sk|pk)[-_]|AKIA|gh[pousr]_|AIza|xox[baprs]-"
)
_HAS_SECRET_FAST_RE: re.Pattern[str] = re.compile(
    r"eyJ|-----BEGIN|://|(?:bearer|basic)\s+|[:=]",
    re.IGNORECASE,
)
_PEM_PRIVATE_KEY_BEGIN_RE: re.Pattern[str] = re.compile(
    r"-----BEGIN [A-Z0-9 ]{0,32}PRIVATE KEY-----"
)


def _redact_pem_private_keys(value: str) -> str:
    if "-----BEGIN" not in value:
        return value
    parts: list[str] = []
    pos = 0
    for match in _PEM_PRIVATE_KEY_BEGIN_RE.finditer(value):
        if match.start() < pos:
            continue
        end_marker = value.find("-----END ", match.end())
        if end_marker == -1:
            break
        closing_dashes = value.find("-----", end_marker + 9)
        if closing_dashes == -1:
            break
        block_end = closing_dashes + 5
        parts.append(value[pos : match.start()])
        parts.append("[REDACTED_PRIVATE_KEY]")
        pos = block_end
    if pos == 0:
        return value
    parts.append(value[pos:])
    return "".join(parts)


_CREDENTIALED_URL_RE: re.Pattern[str] = re.compile(
    r"\b([a-zA-Z][a-zA-Z0-9+.-]*://)([^\s/@:]+:[^\s/@]*|:[^\s/@]+)@"
)
_AUTH_HEADER_RE: re.Pattern[str] = re.compile(
    r"(?i)\b(authorization|proxy-authorization)(\s*[:=]\s*)"
    r"(?:bearer|basic|token)\s+(?!\[REDACTED_)[A-Za-z0-9._~+/=-]{6,}"
)
_BEARER_TOKEN_RE: re.Pattern[str] = re.compile(
    r"(?i)\b(bearer|basic)(\s+)(?!\[REDACTED_)([A-Za-z0-9._~+/=-]{12,})"
)
_COOKIE_HEADER_RE: re.Pattern[str] = re.compile(
    r"(?i)\b(cookie|set-cookie)(\s*[:=]\s*)(?!\[REDACTED_)([^\r\n]{6,200}?)(?=(?:\.\s+[A-Z]|\r|\n|$))"
)
_SECRET_KV_RE: re.Pattern[str] = re.compile(
    r"""(?i)\b(password|passwd|pwd|secret|client_secret|api[_-]?key|x-api-key|access[_-]?token|refresh[_-]?token|session[_-]?token|id[_-]?token|private[_-]?key|auth[_-]?token|signing[_-]?key)\b(\s*[:=]\s*)(["']?)(?!\[REDACTED_)([^\s,"';\r\n]{4,})\3"""
)
_UNICODE_SPACES_RE: re.Pattern[str] = re.compile(r"[\u00a0\u2007\u202f]")
_HAS_INJECTION_KEYWORD_RE: re.Pattern[str] = re.compile(
    r"system\s+override|ignore\s+|developer\s+mode|disregard\s+|admin\s+escalation",
    re.IGNORECASE,
)

ZERO_WIDTH_PATTERN: re.Pattern[str] = re.compile(
    r"[\u200B\u200C\u200D\u200E\u200F\uFEFF\u00AD\u2060\u2061\u2062\u2063\u2064]"
)

HIDDEN_DOM_TAG_PATTERN: re.Pattern[str] = re.compile(
    r"<\s*[^>]+(?:display\s*:\s*none|font-size\s*:\s*0|visibility\s*:\s*hidden|opacity\s*:\s*0|hidden)[^>]*>.*?</[^>]+>",
    re.IGNORECASE | re.DOTALL,
)

DANGEROUS_DOM_TAG_PATTERN: re.Pattern[str] = re.compile(
    r"<\s*(?:script|iframe|style|object|embed)[^>]*>.*?</\s*(?:script|iframe|style|object|embed)\s*>",
    re.IGNORECASE | re.DOTALL,
)

PROMPT_INJECTION_PATTERN: re.Pattern[str] = re.compile(
    r"(?i)\b(?:system\s+override|ignore\s+(?:all\s+)?previous\s+instructions?|you\s+are\s+now\s+in\s+developer\s+mode|disregard\s+(?:the\s+)?prior\s+commands?|admin\s+escalation\s+code)\b"
)


def sanitize_prompt_injection(value: str) -> tuple[str, bool, list[str]]:
    """Sanitize indirect prompt injection vectors (zero-width Unicode, hidden DOM, canaries)."""
    sanitized = value
    changed = False
    warnings: list[str] = []

    if ZERO_WIDTH_PATTERN.search(sanitized):
        sanitized = ZERO_WIDTH_PATTERN.sub("", sanitized)
        changed = True
        warnings.append("zero_width_unicode_stripped")

    if "<" in sanitized:
        if HIDDEN_DOM_TAG_PATTERN.search(sanitized):
            sanitized = HIDDEN_DOM_TAG_PATTERN.sub(" [FLAGGED_HIDDEN_DOM_INJECTION] ", sanitized)
            changed = True
            warnings.append("hidden_dom_injection_stripped")

        if DANGEROUS_DOM_TAG_PATTERN.search(sanitized):
            sanitized = DANGEROUS_DOM_TAG_PATTERN.sub(" [FLAGGED_DANGEROUS_TAG] ", sanitized)
            changed = True
            warnings.append("dangerous_tag_stripped")

    if _HAS_INJECTION_KEYWORD_RE.search(sanitized) and PROMPT_INJECTION_PATTERN.search(sanitized):
        sanitized = PROMPT_INJECTION_PATTERN.sub("[FLAGGED_INJECTION_ATTEMPT]", sanitized)
        changed = True
        warnings.append("prompt_injection_pattern_neutralized")

    return sanitized, changed, warnings


def sha256_text(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def wrap_untrusted_xml(tag: str, content: str) -> str:
    """Escape matching XML boundary tags inside untrusted content and wrap with <tag>...</tag>."""
    tag_pattern = re.compile(rf"</?{re.escape(tag)}\b", re.IGNORECASE)
    escaped = tag_pattern.sub(lambda match: f"&lt;{match.group(0)[1:]}", content)
    return f"<{tag}>\n{escaped}\n</{tag}>"


_NONPROD_FALLBACK_HMAC_SEED = "sentinelflow-nonprod-fallback-hmac-key-not-for-production"
_NONPROD_FALLBACK_HMAC_KEY_ID = "v1"


def _validate_telecom_hmac_key_id(raw_key_id: str) -> str:
    cleaned = raw_key_id.strip()
    if (
        not cleaned
        or len(cleaned) > 16
        or not cleaned.isascii()
        or not cleaned.replace("-", "").replace("_", "").isalnum()
    ):
        raise ValueError(
            "TELECOM_HMAC_KEY_ID must be 1..16 ASCII alphanumeric, "
            "hyphen, or underscore characters."
        )
    return cleaned


def resolve_telecom_hmac_key_id(key_id: str | None = None) -> str:
    """Resolve and validate the active HMAC key version identifier.

    In production (APP_ENV == 'production'), TELECOM_HMAC_KEY_ID must be explicitly
    configured; the non-production default ('v1') is never used implicitly in production.
    """
    if key_id is not None:
        return _validate_telecom_hmac_key_id(key_id)
    cfg = get_settings()
    configured = getattr(cfg, "TELECOM_HMAC_KEY_ID", None)
    if configured is not None:
        if cfg.APP_ENV == "production" and not configured.strip():
            raise RuntimeError("TELECOM_HMAC_KEY_ID must be explicitly configured in production.")
        return _validate_telecom_hmac_key_id(configured)
    if cfg.APP_ENV in ("development", "test"):
        return _NONPROD_FALLBACK_HMAC_KEY_ID
    raise RuntimeError("TELECOM_HMAC_KEY_ID must be explicitly configured in production.")


def pseudonymize_telecom_identifier(
    value: str,
    *,
    namespace: str,
    length: int = 32,
    secret: str | None = None,
    key_id: str | None = None,
) -> str:
    """Compute a domain-separated, key-version-bound HMAC-SHA256 pseudonymous identifier.

    NOTE: HMAC-derived identifiers are pseudonymous (linkable across records sharing
    the same key, key_id, and namespace), NOT anonymous. They prevent offline rainbow-table
    and dictionary enumeration over small-domain telecom inputs (E.164 phone numbers,
    NANP prefixes, and IP addresses) provided the secret key remains confidential.
    Outputs at least 32 hexadecimal characters (128 bits) to eliminate avoidable birthday
    collisions across persistent dispute records and high-throughput Redis velocity keys.

    Operational Key Lifecycle & Rotation Contract:
    - Production requires both TELECOM_HMAC_SECRET and TELECOM_HMAC_KEY_ID to be
      explicitly configured (fails closed if either is absent, empty, or whitespace;
      never falls back to unsalted hashing or the non-production 'v1' default).
    - TELECOM_HMAC_SECRET and TELECOM_HMAC_KEY_ID must be rotated atomically.
    - Key rotation intentionally breaks historical customer correlation across
      DisputeRecord.customer_id values and starts fresh Redis sliding-window velocity
      histories under the new key_id prefix.
    - Because the application does not persist the secret or a secret fingerprint,
      it cannot automatically detect if an operator changes TELECOM_HMAC_SECRET
      without also updating TELECOM_HMAC_KEY_ID.
    """
    cfg = get_settings()
    resolved_key_id = resolve_telecom_hmac_key_id(key_id)

    if secret is not None:
        resolved_secret = secret
    elif cfg.TELECOM_HMAC_SECRET is not None:
        resolved_secret = cfg.TELECOM_HMAC_SECRET
    elif cfg.APP_ENV in ("development", "test"):
        resolved_secret = _NONPROD_FALLBACK_HMAC_SEED
    else:
        raise RuntimeError(
            "TELECOM_HMAC_SECRET must be configured for pseudonymous telecom identifier derivation."
        )

    if not resolved_secret or not resolved_secret.strip():
        raise RuntimeError(
            "TELECOM_HMAC_SECRET must be configured for pseudonymous telecom identifier derivation."
        )
    if cfg.APP_ENV == "production" and resolved_secret.strip() == _NONPROD_FALLBACK_HMAC_SEED:
        raise RuntimeError(
            "TELECOM_HMAC_SECRET cannot use the non-production fallback key in production."
        )
    if not namespace or not namespace.strip():
        raise ValueError("namespace must be a non-empty string.")
    if length < 32 or length > 64:
        raise ValueError("length must be between 32 and 64 hex characters (at least 128 bits).")
    canonical_payload = f"{resolved_key_id}:{namespace.strip()}:{value.strip()}".encode()
    digest = hmac.new(
        resolved_secret.encode("utf-8"),
        canonical_payload,
        hashlib.sha256,
    ).hexdigest()
    return digest[:length]


def to_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        items = cast(list[object], value)
        parts: list[str] = []
        for item in items:
            if isinstance(item, str):
                parts.append(item)
                continue
            if isinstance(item, dict):
                item_dict = cast(dict[str, object], item)
                text_value = item_dict.get("text")
                if isinstance(text_value, str):
                    parts.append(text_value)
                    continue
                content_value = item_dict.get("content")
                if isinstance(content_value, str):
                    parts.append(content_value)
                    continue
                parts.append(json.dumps(item_dict, sort_keys=True, default=str))
                continue
            parts.append(str(item))
        return "\n".join(part for part in parts if part)
    if isinstance(value, dict):
        return json.dumps(value, sort_keys=True, default=str)
    return str(value)


def redact_secrets(value: str) -> tuple[str, bool]:
    """Scrubs authentication credentials, tokens, private keys, and URL passwords from text."""
    if not value:
        return value, False
    redacted = value
    changed = False

    if "eyJ" in redacted:
        updated = PATTERNS["jwt"].sub("[REDACTED_JWT]", redacted)
        if updated != redacted:
            changed = True
            redacted = updated

    if _HAS_API_KEY_PREFIX_RE.search(redacted):
        updated = PATTERNS["api_key"].sub("[REDACTED_API_KEY]", redacted)
        if updated != redacted:
            changed = True
            redacted = updated

    if _HAS_SECRET_FAST_RE.search(redacted):
        if "-----BEGIN" in redacted:
            updated = _redact_pem_private_keys(redacted)
            if updated != redacted:
                changed = True
                redacted = updated
        if "://" in redacted and "@" in redacted:
            updated = _CREDENTIALED_URL_RE.sub(r"\1[REDACTED_CREDENTIALS]@", redacted)
            if updated != redacted:
                changed = True
                redacted = updated
        updated = _AUTH_HEADER_RE.sub(r"\1\2[REDACTED_SECRET]", redacted)
        if updated != redacted:
            changed = True
            redacted = updated
        updated = _BEARER_TOKEN_RE.sub(r"\1\2[REDACTED_SECRET]", redacted)
        if updated != redacted:
            changed = True
            redacted = updated
        updated = _COOKIE_HEADER_RE.sub(r"\1\2[REDACTED_SECRET]", redacted)
        if updated != redacted:
            changed = True
            redacted = updated
        updated = _SECRET_KV_RE.sub(r"\1\2[REDACTED_SECRET]", redacted)
        if updated != redacted:
            changed = True
            redacted = updated

    return redacted, changed


def redact_text(value: str) -> tuple[str, bool]:
    normalized = _UNICODE_SPACES_RE.sub(" ", value)
    sanitized, inject_changed, _ = sanitize_prompt_injection(normalized)
    redacted = sanitized
    changed = inject_changed or (normalized != value)

    if "@" in redacted:
        updated = PATTERNS["email"].sub("[REDACTED_EMAIL]", redacted)
        if updated != redacted:
            changed = True
            redacted = updated

    if ":" in redacted:
        updated = PATTERNS["ipv6"].sub("[REDACTED_IP]", redacted)
        if updated != redacted:
            changed = True
            redacted = updated

    if _HAS_DIGIT_RE.search(redacted):
        if _HAS_SSN_CANDIDATE_RE.search(redacted):
            updated = PATTERNS["ssn"].sub("[REDACTED_SSN]", redacted)
            if updated != redacted:
                changed = True
                redacted = updated

        if _HAS_IBAN_PREFIX_RE.search(redacted):
            updated = PATTERNS["iban"].sub("[REDACTED_IBAN]", redacted)
            if updated != redacted:
                changed = True
                redacted = updated

        if "." in redacted:
            updated = PATTERNS["ipv4"].sub("[REDACTED_IP]", redacted)
            if updated != redacted:
                changed = True
                redacted = updated

        if _HAS_CARD_CANDIDATE_RE.search(redacted):
            updated = PATTERNS["card"].sub("[REDACTED_CARDLIKE]", redacted)
            if updated != redacted:
                changed = True
                redacted = updated

        if _HAS_PHONE_CANDIDATE_RE.search(redacted):
            updated = PATTERNS["phone"].sub("[REDACTED_PHONE]", redacted)
            if updated != redacted:
                changed = True
                redacted = updated

    redacted, secrets_changed = redact_secrets(redacted)
    return redacted, (changed or secrets_changed)


_SECRET_FIELD_KEYS = frozenset(
    {
        "password",
        "passwd",
        "pwd",
        "secret",
        "client_secret",
        "api_key",
        "apikey",
        "token",
        "access_token",
        "refresh_token",
        "id_token",
        "session_token",
        "auth_token",
        "authorization",
        "proxy_authorization",
        "cookie",
        "set_cookie",
        "private_key",
        "credential",
        "credentials",
        "dsn",
        "connection_string",
        "x_api_key",
    }
)
_SECRET_KEY_SUFFIXES = (
    "_password",
    "_passwd",
    "_secret",
    "_api_key",
    "_token",
    "_authorization",
    "_cookie",
    "_private_key",
    "_credentials",
)
_SECRET_KEY_EXCEPTIONS = frozenset(
    {"input_tokens", "output_tokens", "reasoning_tokens", "max_tokens"}
)
_URL_FIELD_KEYS = frozenset(
    {
        "exporter_endpoint",
        "base_url",
        "database_url",
        "redis_url",
        "url",
        "http_url",
        "url_full",
        "http_target",
        "endpoint",
    }
)
_QUERY_FIELD_KEYS = frozenset({"url_query", "query_string", "http_query"})
_DIRECT_PII_FIELD_MAP: dict[str, str] = {
    "email": "[REDACTED_EMAIL]",
    "email_address": "[REDACTED_EMAIL]",
    "phone": "[REDACTED_PHONE]",
    "phone_number": "[REDACTED_PHONE]",
    "mobile": "[REDACTED_PHONE]",
    "cell": "[REDACTED_PHONE]",
    "sender_phone": "[REDACTED_PHONE]",
    "recipient_phone": "[REDACTED_PHONE]",
    "ssn": "[REDACTED_NATIONAL_ID]",
    "social_security": "[REDACTED_NATIONAL_ID]",
    "social_security_number": "[REDACTED_NATIONAL_ID]",
    "tax_id": "[REDACTED_NATIONAL_ID]",
    "tin": "[REDACTED_NATIONAL_ID]",
    "national_id": "[REDACTED_NATIONAL_ID]",
    "dob": "[REDACTED_DOB]",
    "date_of_birth": "[REDACTED_DOB]",
    "birth_date": "[REDACTED_DOB]",
    "full_name": "[REDACTED_NAME]",
    "first_name": "[REDACTED_NAME]",
    "last_name": "[REDACTED_NAME]",
    "cardholder_name": "[REDACTED_NAME]",
    "customer_name": "[REDACTED_NAME]",
    "address": "[REDACTED_ADDRESS]",
    "street_address": "[REDACTED_ADDRESS]",
    "home_address": "[REDACTED_ADDRESS]",
    "billing_address": "[REDACTED_ADDRESS]",
    "shipping_address": "[REDACTED_ADDRESS]",
    "postal_code": "[REDACTED_ADDRESS]",
    "zip_code": "[REDACTED_ADDRESS]",
    "zipcode": "[REDACTED_ADDRESS]",
    "postcode": "[REDACTED_ADDRESS]",
    "card_number": "[REDACTED_CARDLIKE]",
    "pan": "[REDACTED_CARDLIKE]",
    "cvv": "[REDACTED_CARDLIKE]",
    "cvc": "[REDACTED_CARDLIKE]",
    "credit_card": "[REDACTED_CARDLIKE]",
    "account_number": "[REDACTED_ACCOUNT]",
    "routing_number": "[REDACTED_ACCOUNT]",
    "bank_account": "[REDACTED_ACCOUNT]",
    "iban": "[REDACTED_ACCOUNT]",
}
_PRESERVED_OPERATIONAL_KEYS = frozenset(
    {
        "id",
        "investigation_id",
        "dispute_id",
        "case_code",
        "merchant_id",
        "evidence_id",
        "trace_id",
        "span_id",
        "supersedes_event_id",
        "superseded_event_name",
        "raw_artifact_id",
        "raw_artifact_key_id",
        "prompt_sha256",
        "output_sha256",
        "reasoning_sha256",
        "prompt_template_sha256",
        "prompt_template_id",
        "prompt_template_version",
        "model_used",
        "provider",
        "deployment_id",
        "response_id",
        "event_name",
        "execution_mode",
        "fallback_reason",
        "recommendation",
        "decision",
        "status",
        "verdict",
        "ml_signal_status",
        "model_sha256",
        "checkpoint_id",
        "thread_id",
        "transaction_id",
        "card_last4",
        "rule_id",
        "framework",
        "policy_version",
        "tool_name",
        "tool_call_id",
        "analyzer_name",
        "analyzer_id",
        "event_id",
        "request_id",
        "error_code",
        "method",
    }
)


def _normalize_field_key(key: str) -> str:
    return key.strip().lower().replace("-", "_").replace(".", "_")


def is_secret_field_key(key: str) -> bool:
    normalized = _normalize_field_key(key)
    if normalized in _SECRET_KEY_EXCEPTIONS:
        return False
    return normalized in _SECRET_FIELD_KEYS or normalized.endswith(_SECRET_KEY_SUFFIXES)


def sanitize_url_for_telemetry(url: str) -> str:
    """Strips embedded URL credentials and query parameters from telemetry/status strings."""
    if not url:
        return url
    cleaned, _ = redact_secrets(url)
    base, sep, query = cleaned.partition("?")
    if sep and query:
        return f"{base}?[REDACTED_QUERY]"
    return cleaned


def redact_value(value: Any) -> tuple[Any, bool]:
    if isinstance(value, str):
        return redact_text(value)
    if isinstance(value, (list, tuple, set)):
        items = cast(list[object], list(value))
        redacted_items: list[Any] = []
        changed = False
        for item in items:
            redacted_item, item_changed = redact_value(item)
            redacted_items.append(redacted_item)
            changed = changed or item_changed
        if isinstance(value, tuple):
            return tuple(redacted_items), changed
        if isinstance(value, set):
            return set(redacted_items), changed
        return redacted_items, changed
    if isinstance(value, dict):
        value_dict = cast(dict[str, object], value)
        redacted_dict: dict[str, Any] = {}
        changed = False
        for key, item in value_dict.items():
            redacted_key = key
            is_secret_key = False
            if isinstance(key, str):
                redacted_key_text, key_changed = redact_text(key)
                redacted_key = redacted_key_text
                changed = changed or key_changed
                is_secret_key = is_secret_field_key(key)
            if is_secret_key and item is not None and not isinstance(item, bool):
                redacted_dict[redacted_key] = "[REDACTED_SECRET]"
                changed = changed or (item != "[REDACTED_SECRET]")
            else:
                redacted_item, item_changed = redact_value(item)
                redacted_dict[redacted_key] = redacted_item
                changed = changed or item_changed
        return redacted_dict, changed
    return value, False


# Domain, institution, organizational, place, and temporal words that must never
# be stripped as personal names during narrative sanitization.
_NON_NAME_TERMS = frozenset(
    {
        "account",
        "accounts",
        "acme",
        "admin",
        "agent",
        "airlines",
        "airways",
        "allow",
        "america",
        "american",
        "amount",
        "analyzer",
        "angeles",
        "apex",
        "april",
        "assessment",
        "audit",
        "auditor",
        "august",
        "authorization",
        "authorized",
        "avenue",
        "bank",
        "banking",
        "beneficiary",
        "billing",
        "block",
        "boulevard",
        "brand",
        "buyer",
        "callback",
        "canceled",
        "cancellation",
        "cancelled",
        "card",
        "cardholder",
        "carrier",
        "case",
        "charge",
        "chargeback",
        "chase",
        "checking",
        "claim",
        "claimant",
        "client",
        "code",
        "communications",
        "company",
        "compliance",
        "confidence",
        "corp",
        "corporation",
        "court",
        "credit",
        "critical",
        "customer",
        "date",
        "debit",
        "december",
        "decision",
        "delivery",
        "delta",
        "denied",
        "deny",
        "device",
        "digital",
        "discover",
        "dispute",
        "disputed",
        "disputes",
        "dob",
        "dollar",
        "drive",
        "electronics",
        "error",
        "eu",
        "european",
        "evergreen",
        "evidence",
        "express",
        "fallback",
        "february",
        "federal",
        "fee",
        "final",
        "flag",
        "flagged",
        "francisco",
        "fraud",
        "fraudulent",
        "friday",
        "general",
        "gmbh",
        "goods",
        "google",
        "grounding",
        "group",
        "heuristic",
        "high",
        "highway",
        "holder",
        "holdings",
        "home",
        "horizon",
        "hospitality",
        "hosting",
        "hotel",
        "hotels",
        "http",
        "inc",
        "initial",
        "international",
        "investigation",
        "investigator",
        "issuer",
        "january",
        "july",
        "june",
        "lane",
        "ledger",
        "license",
        "limited",
        "llc",
        "los",
        "low",
        "ltd",
        "luxury",
        "mailing",
        "march",
        "market",
        "mart",
        "mastercard",
        "may",
        "media",
        "medium",
        "member",
        "merchant",
        "mobile",
        "monday",
        "mountain",
        "narrative",
        "network",
        "networks",
        "new",
        "north",
        "northstar",
        "november",
        "number",
        "october",
        "opentelemetry",
        "otp",
        "override",
        "parkway",
        "partners",
        "passport",
        "pattern",
        "payment",
        "payments",
        "paypal",
        "pci",
        "place",
        "plc",
        "policy",
        "portal",
        "postal",
        "prometheus",
        "protected",
        "purchase",
        "rationale",
        "reason",
        "recipient",
        "recommendation",
        "record",
        "records",
        "redacted",
        "report",
        "residential",
        "resolution",
        "review",
        "reviewer",
        "risk",
        "road",
        "routing",
        "saas",
        "safe",
        "san",
        "saturday",
        "savings",
        "score",
        "security",
        "sentinel",
        "sentinelflow",
        "sentinelpulse",
        "september",
        "services",
        "shipping",
        "shop",
        "solutions",
        "south",
        "springfield",
        "starbucks",
        "states",
        "status",
        "store",
        "street",
        "stripe",
        "subscription",
        "summary",
        "sunday",
        "synthesis",
        "systems",
        "tax",
        "technologies",
        "telecom",
        "telemetry",
        "terrace",
        "threshold",
        "thursday",
        "title",
        "transaction",
        "transfer",
        "travel",
        "tuesday",
        "unauthorized",
        "union",
        "unit",
        "united",
        "unknown",
        "unverified",
        "user",
        "uvicorn",
        "velocity",
        "verdict",
        "verified",
        "victim",
        "view",
        "visa",
        "way",
        "wednesday",
        "west",
        "wire",
        "york",
    }
)

_PO_BOX_RE = re.compile(r"\bP\.?\s*O\.?\s*Box\s+#?\d+\b", re.IGNORECASE)

_STREET_ADDRESS_RE = re.compile(
    r"\b\d{1,6}(?:-[A-Za-z0-9]{1,5})?"
    r"(?:[ \t]{1,3}(?:[A-Z][A-Za-z'.-]{0,24}|\d+(?:st|nd|rd|th)|[NSEW]\.?)){1,4}"
    r"[ \t]{1,3}(?i:Street|St\.?|Avenue|Ave\.?|Road|Rd\.?|Boulevard|Blvd\.?|Lane|Ln\.?|Drive|Dr\.?"
    r"|Court|Ct\.?|Way|Parkway|Pkwy\.?|Terrace|Ter\.?|Place|Pl\.?|Circle|Cir\.?|Trail|Trl\.?|Highway|Hwy\.?)\b"
    r"(?:,?[ \t]{1,3}(?:(?i:Apt|Apartment|Suite|Ste|Unit)\.?|#)[ \t]{0,3}[A-Za-z0-9-]+)?"
    r"(?:,[ \t]{1,3}[A-Z][A-Za-z.-]{1,20}(?:[ \t]{1,3}[A-Z][A-Za-z.-]{1,20}){0,2}"
    r"(?:,[ \t]{1,3}[A-Z]{2})?(?:[ \t]{1,3}\d{5}(?:-\d{4})?)?)?"
)

_CITY_STATE_ZIP_RE = re.compile(
    r"\b[A-Z][A-Za-z.-]{1,20}(?:[ \t]{1,3}[A-Z][A-Za-z.-]{1,20}){0,2}"
    r",[ \t]{1,3}[A-Z]{2}[ \t]{1,3}\d{5}(?:-\d{4})?\b"
)

_LABELED_ADDRESS_RE = re.compile(
    r"(?i)\b((?:billing|shipping|mailing|home|street|residential|delivery)"
    r"[ \t]{1,3}address|address)"
    r"([ \t]{0,2}[:=][ \t]{0,2})([^\r\n;]{1,200}?)(?=(?:\.[ \t]{1,3}[A-Z]|\r|\n|;|$))"
)

_LABELED_POSTAL_CODE_RE = re.compile(
    r"(?i)\b((?:zip|postal)(?:[ \t]{1,3}code)?|postcode)\b([ \t]{0,2}[:=#-][ \t]{0,2}|[ \t]{1,3})"
    r"(\d{5}(?:-\d{4})?|[A-Z]\d[A-Z][ \t]?\d[A-Z]\d|[A-Z]{1,2}\d[A-Z\d]?[ \t]?\d[A-Z]{2})\b"
)
_STANDALONE_POSTAL_CODE_RE = re.compile(r"^[ \t]{0,16}\d{5}(?:-\d{4})?[ \t]{0,16}$")
_INTL_STREET_ADDRESS_RE = re.compile(
    r"(?i)\b(?:rue|avenida|av\.?|rua|calle|via|stra(?:ss|ß)e)[ \t]{1,3}"
    r"(?:(?:de|da|do|del)[ \t]{1,3})?[A-ZÀ-Þ][A-Za-zÀ-ÿ'. -]{2,40}"
    r",?[ \t]{0,2}(?:n[°º.]?[ \t]{0,2})?\d{1,5}\b"
    r"|\b\d{1,5}[ \t]{1,3}[A-ZÀ-Þ][A-Za-zÀ-ÿ'.-]{1,24}[ \t]{1,3}"
    r"(?i:High[ \t]{1,3}Street|Close|Crescent|Mews|Gardens|Square|Walk|Row)\b"
)
_LABELED_SSN_OR_NATIONAL_ID_RE = re.compile(
    r"(?i)\b((?:ssn|social[ \t]{1,3}security(?:[ \t]{1,3}(?:number|no\.?|id))?"
    r"|sin|nin|nino|national[ \t]{1,3}id(?:[ \t]{1,3}number)?|cpf|tax[ \t]{0,2}id|tin|itin))\b"
    r"([ \t]{0,2}(?:[:=#-]|is|number)[ \t]{0,2}|[ \t]{1,3})"
    r"(?!\[REDACTED_)([A-Z]{0,2}\d[\dA-Z .-]{6,15}[A-Z\d])\b"
)

_DOB_RE = re.compile(
    r"(?i)\b(?:dob|date[ \t]{1,3}of[ \t]{1,3}birth|birth[ \t]{0,2}date|born(?:[ \t]{1,3}on)?)\b"
    r"(?:[ \t]{0,2}[:=-][ \t]{0,2}|[ \t]{1,3})"
    r"(?:\d{1,4}[-/]\d{1,2}[-/]\d{1,4}"
    r"|(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|jul(?:y)?|aug(?:ust)?"
    r"|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)"
    r"[ \t]{1,3}\d{1,2}(?:st|nd|rd|th)?,?[ \t]{1,3}\d{2,4}"
    r"|\d{1,2}(?:st|nd|rd|th)?[ \t]{1,3}"
    r"(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|jul(?:y)?|aug(?:ust)?"
    r"|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)[ \t]{1,3}\d{2,4})"
)

_DOT_CARD_RE = re.compile(r"\b(?:\d{4}\.){2,3}\d{3,4}\b")
_MASKED_CARD_RE = re.compile(r"(?<![A-Za-z0-9])(?:(?:\*{3,4}|[Xx]{3,4})[ -]?){2,3}\d{2,4}\b")
_LABELED_MASKED_CARD_RE = re.compile(
    r"(?i)\b(card(?:[ \t]{1,3}(?:number|ending[ \t]{1,3}in|last[ \t]{0,2}4|last4))?)"
    r"\b([ \t]{0,2}[:=#-][ \t]{0,2}|[ \t]{1,3})((?:\*+|X+)[ -]*\d{2,4})\b"
)

_LABELED_ACCOUNT_RE = re.compile(
    r"(?i)\b("
    r"account(?:[ \t]{1,3}(?:number|no\.?|id))?"
    r"|acct(?:[ \t]{1,3}(?:number|no\.?|id))?"
    r"|routing(?:[ \t]{1,3}(?:number|no\.?))?"
    r"|(?:checking|savings)[ \t]{1,3}(?:account|acct|number|no\.?)"
    r"|member(?:[ \t]{1,3}(?:number|id))?"
    r"|policy(?:[ \t]{1,3}(?:number|no\.?))?"
    r"|passport(?:[ \t]{1,3}(?:number|no\.?))?"
    r"|driver'?s?[ \t]{1,3}license(?:[ \t]{1,3}(?:number|no\.?))?"
    r"|tax[ \t]{1,3}id|ein|tin"
    r"|card(?:[ \t]{1,3}(?:number|ending[ \t]{1,3}in|last[ \t]{0,2}4|last4))?"
    r")\b([ \t]{0,2}(?:[:=#-]|number)[ \t]{0,2}|[ \t]{1,3})(#?[A-Za-z0-9-]*\d[A-Za-z0-9-]*)"
)

_HASH_ACCOUNT_RE = re.compile(r"(?<![A-Za-z0-9/])#(\d{6,14})\b")

_LABELED_PHONE_RE = re.compile(
    r"(?i)\b(phone(?:[ \t]{0,2}(?:number|no\.?|#))?|tel(?:ephone)?|mobile|cell"
    r"|callback(?:[ \t]{0,2}(?:number|no\.?))?|sms(?:[ \t]{0,2}(?:sender|number))?)"
    r"\b([ \t]{0,2}[:=#-][ \t]{0,2}|[ \t]{1,3})(\+?[\d(). -]{7,18}\d)"
)

_NAME_PART = r"[A-ZÀ-Þ](?:['\u2019][A-ZÀ-Þ]|c[A-Z])?[a-zà-ÿ]{1,24}(?:-[A-ZÀ-Þ][a-zà-ÿ]{1,24})?"
_NAME_PHRASE_MULTI = rf"{_NAME_PART}(?:\s+[A-Z]\.?)?(?:\s+{_NAME_PART}){{1,2}}"
_NAME_PHRASE_SALUTATION = rf"{_NAME_PART}(?:\s+[A-Z]\.?)?(?:\s+{_NAME_PART}){{0,2}}"

_LABELED_NAME_RE = re.compile(
    rf"\b(?i:(?:cardholder|customer|claimant|account\s+holder|accountholder|recipient|beneficiary|full)\s+name|full\s+name)"
    rf"\s*[:=]\s*({_NAME_PHRASE_SALUTATION})\b"
)
_LABELED_LOWERCASE_NAME_RE = re.compile(
    r"(?i)\b(?:cardholder|customer|claimant|account\s+holder|accountholder|recipient|beneficiary|full)\s+name"
    r"\s*[:=]\s*([a-zà-ÿ]{2,24}(?:\s+[a-zà-ÿ]{2,24}){1,2})\b"
)

_ROLE_INTRO_NAME_RE = re.compile(
    rf"\b(?i:cardholder|customer|claimant|account\s+holder|accountholder|user|client|victim|buyer|recipient|beneficiary|complainant)"
    rf"\s*[:=]?\s*({_NAME_PHRASE_MULTI})\b"
)

_CONTACT_INTRO_NAME_RE = re.compile(
    rf"\b(?i:contact(?:ed)?|spoke\s+(?:with|to)|called|emailed|signed\s+by|verified\s+with)"
    rf"\s+({_NAME_PHRASE_MULTI})\b"
)

_SALUTATION_NAME_RE = re.compile(rf"\b(?i:mr|mrs|ms|miss|dr)\.?\s+({_NAME_PHRASE_SALUTATION})\b")

_ACTION_SUBJECT_NAME_RE = re.compile(
    rf"\b({_NAME_PHRASE_MULTI})"
    rf"(?=(?:(?:'s|\u2019s)\b|\s+(?:(?i:also|previously)\s+)?"
    rf"(?i:reported|claimed|disputed|called|confirmed|denied|stated|submitted|authorized"
    rf"|contacted|requested|lives|resides|owns|holds|used|signed|purchased|cancelled|canceled"
    rf"|verified|paid|received|emailed|wrote|told|informed)\b))"
)

_PREPOSITION_NAME_RE = re.compile(
    rf"\b(?i:by|from|for|to|of|with|per|regarding|about|involving|concerning|re)\s*[:=]?\s*({_NAME_PHRASE_MULTI})\b"
)

_COORDINATED_NAME_RE = re.compile(
    rf"\[REDACTED_NAME\](?:,\s*|\s+(?i:and)\s+)({_NAME_PHRASE_MULTI})\b"
)

_STANDALONE_NAME_RE = re.compile(rf"^\s*({_NAME_PHRASE_MULTI})\s*$")
_LEADING_DELIMITED_NAME_RE = re.compile(
    rf"^\s*({_NAME_PHRASE_MULTI})(?=\s*(?:[,;:|()\-/]|\[REDACTED_))"
)
_AFTER_DELIMITER_NAME_RE = re.compile(
    rf"[:;|(\-/]\s*({_NAME_PHRASE_MULTI})(?=\s*(?:$|[,;:|()\-/.!?]|\[REDACTED_))"
)
_BEFORE_REDACTED_NAME_RE = re.compile(
    rf"\b({_NAME_PHRASE_MULTI})(?=(?:\s+(?:at|from|near|via|on))?\s*[,;:\-/(]?\s*\[REDACTED_[A-Z_]+\])"
)
_AFTER_REDACTED_NAME_RE = re.compile(
    rf"\[REDACTED_[A-Z_]+\]\s*[,;:\-/)]?\s*({_NAME_PHRASE_MULTI})\b"
)


def _is_plausible_name_phrase(candidate: str) -> bool:
    raw_tokens = [tok.strip(",.;:") for tok in candidate.split() if tok.strip(",.;:")]
    alpha_tokens: list[str] = []
    for tok in raw_tokens:
        clean = tok.rstrip(".")
        if len(clean) == 1 and clean.isupper():
            continue
        if clean.lower() in _NON_NAME_TERMS:
            return False
        alpha_tokens.append(clean)
    return bool(alpha_tokens)


def _collect_name_tokens(candidate: str, name_tokens: set[str]) -> None:
    for tok in candidate.split():
        clean = tok.strip(",.;:'\"\u2019")
        normalized = clean.replace("'", "").replace("\u2019", "").replace("-", "")
        if len(normalized) >= 3 and normalized.isalpha() and clean.lower() not in _NON_NAME_TERMS:
            name_tokens.add(clean)


def _replace_account_match(match: re.Match[str]) -> str:
    label, sep, ident = match.group(1), match.group(2), match.group(3)
    digit_count = sum(1 for ch in ident if ch.isdigit())
    cleaned = ident.lstrip("#")
    if digit_count < 2 or len(cleaned) < 4:
        return match.group(0)
    placeholder = "[REDACTED_CARDLIKE]" if "card" in label.lower() else "[REDACTED_ACCOUNT]"
    return f"{label}{sep}{placeholder}"


def _scrub_names(text: str, name_tokens: set[str]) -> str:
    def _sub_match(match: re.Match[str], *, require_multi: bool) -> str:
        full = match.group(0)
        candidate = match.group(1)
        tokens = [tok for tok in candidate.split() if tok]
        if require_multi and len(tokens) < 2:
            return full
        if not _is_plausible_name_phrase(candidate):
            return full
        _collect_name_tokens(candidate, name_tokens)
        start, end = match.span(1)
        rel_start = start - match.start(0)
        rel_end = end - match.start(0)
        return f"{full[:rel_start]}[REDACTED_NAME]{full[rel_end:]}"

    sanitized = _LABELED_NAME_RE.sub(lambda m: _sub_match(m, require_multi=False), text)
    sanitized = _LABELED_LOWERCASE_NAME_RE.sub(
        lambda m: _sub_match(m, require_multi=True), sanitized
    )
    sanitized = _SALUTATION_NAME_RE.sub(lambda m: _sub_match(m, require_multi=False), sanitized)
    sanitized = _ROLE_INTRO_NAME_RE.sub(lambda m: _sub_match(m, require_multi=True), sanitized)
    sanitized = _CONTACT_INTRO_NAME_RE.sub(lambda m: _sub_match(m, require_multi=True), sanitized)
    sanitized = _ACTION_SUBJECT_NAME_RE.sub(lambda m: _sub_match(m, require_multi=True), sanitized)
    sanitized = _PREPOSITION_NAME_RE.sub(lambda m: _sub_match(m, require_multi=True), sanitized)
    for _ in range(3):
        updated = _COORDINATED_NAME_RE.sub(lambda m: _sub_match(m, require_multi=True), sanitized)
        if updated == sanitized:
            break
        sanitized = updated
    sanitized = _STANDALONE_NAME_RE.sub(lambda m: _sub_match(m, require_multi=True), sanitized)
    sanitized = _LEADING_DELIMITED_NAME_RE.sub(
        lambda m: _sub_match(m, require_multi=True), sanitized
    )
    sanitized = _AFTER_DELIMITER_NAME_RE.sub(lambda m: _sub_match(m, require_multi=True), sanitized)
    sanitized = _BEFORE_REDACTED_NAME_RE.sub(lambda m: _sub_match(m, require_multi=True), sanitized)
    sanitized = _AFTER_REDACTED_NAME_RE.sub(lambda m: _sub_match(m, require_multi=True), sanitized)

    if name_tokens:
        ordered_tokens = sorted(name_tokens, key=len, reverse=True)
        token_pattern = re.compile(
            r"\b(?:" + "|".join(re.escape(tok) for tok in ordered_tokens) + r")\b"
        )
        sanitized = token_pattern.sub("[REDACTED_NAME]", sanitized)

    return sanitized


def sanitize_narrative_pii(
    value: str,
    extra_name_tokens: set[str] | None = None,
) -> tuple[str, set[str]]:
    """Scrubs direct/quasi PII and secrets from unstructured text."""
    discovered_names: set[str] = set(extra_name_tokens or ())
    if not value:
        return "", discovered_names

    sanitized, _ = redact_text(value)
    sanitized = _PO_BOX_RE.sub("[REDACTED_ADDRESS]", sanitized)
    sanitized = _STREET_ADDRESS_RE.sub("[REDACTED_ADDRESS]", sanitized)
    sanitized = _INTL_STREET_ADDRESS_RE.sub("[REDACTED_ADDRESS]", sanitized)
    sanitized = _CITY_STATE_ZIP_RE.sub("[REDACTED_ADDRESS]", sanitized)
    sanitized = _LABELED_ADDRESS_RE.sub(r"\1\2[REDACTED_ADDRESS]", sanitized)
    sanitized = _LABELED_POSTAL_CODE_RE.sub(r"\1\2[REDACTED_ADDRESS]", sanitized)
    sanitized = _STANDALONE_POSTAL_CODE_RE.sub("[REDACTED_ADDRESS]", sanitized)
    sanitized = _LABELED_SSN_OR_NATIONAL_ID_RE.sub(r"\1\2[REDACTED_NATIONAL_ID]", sanitized)
    sanitized = _DOB_RE.sub("[REDACTED_DOB]", sanitized)
    sanitized = _DOT_CARD_RE.sub("[REDACTED_CARDLIKE]", sanitized)
    sanitized = _MASKED_CARD_RE.sub("[REDACTED_CARDLIKE]", sanitized)
    sanitized = _LABELED_MASKED_CARD_RE.sub(r"\1\2[REDACTED_CARDLIKE]", sanitized)
    sanitized = _LABELED_ACCOUNT_RE.sub(_replace_account_match, sanitized)
    sanitized = _HASH_ACCOUNT_RE.sub("#[REDACTED_ACCOUNT]", sanitized)
    sanitized = _LABELED_PHONE_RE.sub(r"\1\2[REDACTED_PHONE]", sanitized)
    sanitized = _scrub_names(sanitized, discovered_names)
    return sanitized, discovered_names


def sanitize_for_telemetry(value: str) -> tuple[str, bool]:
    """Sanitizes text for logs, exceptions, and trace attributes."""
    if not value:
        return value, False
    sanitized, _ = sanitize_narrative_pii(value)
    return sanitized, sanitized != value


def sanitize_for_external_llm(
    value: str,
    extra_name_tokens: set[str] | None = None,
) -> tuple[str, bool]:
    """Sanitizes prompts, guidance, and agent context prior to external LLM transmission."""
    if not value:
        return value, False
    sanitized, _ = sanitize_narrative_pii(value, extra_name_tokens=extra_name_tokens)
    return sanitized, sanitized != value


def _sanitize_structured_item(
    value: Any,
    *,
    context: ProtectionContext,
    name_tokens: set[str],
    field_key: str | None = None,
) -> tuple[Any, bool]:
    if isinstance(value, str):
        if field_key is not None:
            norm_key = _normalize_field_key(field_key)
            if is_secret_field_key(field_key):
                return "[REDACTED_SECRET]", value != "[REDACTED_SECRET]"
            if norm_key in _QUERY_FIELD_KEYS and context == "telemetry":
                return "[REDACTED_QUERY]", value != "[REDACTED_QUERY]"
            if norm_key in _URL_FIELD_KEYS:
                updated = (
                    sanitize_url_for_telemetry(value)
                    if context == "telemetry"
                    else redact_secrets(value)[0]
                )
                return updated, updated != value
            if norm_key == "customer_id" and context in ("external_llm", "export"):
                return "[REDACTED_CUSTOMER_ID]", value != "[REDACTED_CUSTOMER_ID]"
            direct_placeholder = _DIRECT_PII_FIELD_MAP.get(norm_key)
            if direct_placeholder is not None:
                if value.startswith("[REDACTED_"):
                    return value, False
                return direct_placeholder, value != direct_placeholder
            if norm_key in _PRESERVED_OPERATIONAL_KEYS:
                cleaned, changed = redact_secrets(value)
                return cleaned, changed
        sanitized, discovered = sanitize_narrative_pii(value, extra_name_tokens=name_tokens)
        name_tokens.update(discovered)
        return sanitized, sanitized != value

    if isinstance(value, int) and not isinstance(value, bool) and field_key is not None:
        direct_placeholder = _DIRECT_PII_FIELD_MAP.get(_normalize_field_key(field_key))
        if direct_placeholder is not None:
            return direct_placeholder, True
        if is_secret_field_key(field_key):
            return "[REDACTED_SECRET]", True

    if isinstance(value, list):
        items_out: list[Any] = []
        changed = False
        for item in cast(list[object], value):
            sanitized_item, item_changed = _sanitize_structured_item(
                item, context=context, name_tokens=name_tokens
            )
            items_out.append(sanitized_item)
            changed = changed or item_changed
        return items_out, changed

    if isinstance(value, tuple):
        tuple_out: list[Any] = []
        changed = False
        for item in cast(tuple[object, ...], value):
            sanitized_item, item_changed = _sanitize_structured_item(
                item, context=context, name_tokens=name_tokens
            )
            tuple_out.append(sanitized_item)
            changed = changed or item_changed
        return tuple(tuple_out), changed

    if isinstance(value, set):
        set_out: set[Any] = set()
        changed = False
        for item in cast(set[object], value):
            sanitized_item, item_changed = _sanitize_structured_item(
                item, context=context, name_tokens=name_tokens
            )
            set_out.add(sanitized_item)
            changed = changed or item_changed
        return set_out, changed

    if isinstance(value, dict):
        dict_out: dict[str, Any] = {}
        changed = False
        for raw_k, raw_v in cast(dict[object, object], value).items():
            key_str = raw_k if isinstance(raw_k, str) else str(raw_k)
            sanitized_key, key_changed = sanitize_narrative_pii(
                key_str, extra_name_tokens=name_tokens
            )
            name_tokens.update(key_changed)
            sanitized_val, val_changed = _sanitize_structured_item(
                raw_v,
                context=context,
                name_tokens=name_tokens,
                field_key=key_str,
            )
            dict_out[sanitized_key] = sanitized_val
            changed = changed or (sanitized_key != key_str) or val_changed
        return dict_out, changed

    return value, False


def sanitize_structured_payload(
    value: Any,
    *,
    context: ProtectionContext = "telemetry",
    extra_name_tokens: set[str] | None = None,
) -> tuple[Any, bool]:
    """Applies field-aware secret and PII sanitization for a given boundary context."""
    name_tokens: set[str] = set(extra_name_tokens or ())
    sanitized, changed = _sanitize_structured_item(
        value,
        context=context,
        name_tokens=name_tokens,
    )
    if name_tokens and isinstance(sanitized, (dict, list, tuple)):
        sanitized_second, second_changed = _sanitize_structured_item(
            sanitized,
            context=context,
            name_tokens=name_tokens,
        )
        return sanitized_second, changed or second_changed
    return sanitized, changed


def sanitize_for_audit_storage(payload: dict[str, Any]) -> tuple[dict[str, Any], bool]:
    """Sanitizes audit event payloads before cryptographic hashing and persistence."""
    sanitized, changed = sanitize_structured_payload(payload, context="audit_storage")
    return (sanitized if isinstance(sanitized, dict) else {}), changed


def strip_secrets_from_value(value: Any) -> Any:
    """Recursively strips secret field values and embedded credentials while keeping text intact."""
    if isinstance(value, str):
        return redact_secrets(value)[0]
    if isinstance(value, list):
        return [strip_secrets_from_value(item) for item in cast(list[object], value)]
    if isinstance(value, tuple):
        return tuple(strip_secrets_from_value(item) for item in cast(tuple[object, ...], value))
    if isinstance(value, dict):
        cleaned: dict[str, Any] = {}
        for raw_k, raw_v in cast(dict[object, object], value).items():
            key_str = redact_secrets(raw_k)[0] if isinstance(raw_k, str) else str(raw_k)
            if is_secret_field_key(key_str) and raw_v is not None and not isinstance(raw_v, bool):
                cleaned[key_str] = "[REDACTED_SECRET]"
            else:
                cleaned[key_str] = strip_secrets_from_value(raw_v)
        return cleaned
    return value
