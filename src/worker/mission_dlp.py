"""Deterministic DLP / sensitive-data output filter for mission replies.

Inspects a proposed outbound ``reply_text`` against the mission's explicit
``allowed_facts``. Any sensitive identifier or payment commitment not
explicitly present in ``allowed_facts`` is flagged so the harness can block
automatic sending and escalate to owner approval.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass

_CPF_RE = re.compile(r"(?<!\d)(\d{3}\.?\d{3}\.?\d{3}-?\d{2})(?!\d)")
_CNPJ_RE = re.compile(r"(?<!\d)(\d{2}\.?\d{3}\.?\d{3}/?\d{4}-?\d{2})(?!\d)")
_CARD_CANDIDATE_RE = re.compile(r"(?<!\d)((?:\d[ -]?){13,19})(?!\d)")
_CARD_GROUPED_16_RE = re.compile(r"(?<!\d)(\d{4}[ -]\d{4}[ -]\d{4}[ -]\d{4})(?!\d)")
_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
_PHONE_RE = re.compile(
    r"(?<!\d)(?:\+\d{1,3}[\s.-]?)?(?:\(\d{2,3}\)[\s.-]?|\d{2}[\s.-])?\d{4,5}[\s.-]\d{4}(?!\d)"
)
_UUID_RE = re.compile(
    r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b"
)
_PAYMENT_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\bchave\s+pix\b", re.IGNORECASE),
    re.compile(r"\bpix\b", re.IGNORECASE),
    re.compile(r"\btransfer[eê]ncia\b", re.IGNORECASE),
    re.compile(r"\bvou\s+pagar\b", re.IGNORECASE),
    re.compile(r"\bpode\s+cobrar\b", re.IGNORECASE),
    re.compile(r"\bfechar\s+(?:a\s+)?compra\b", re.IGNORECASE),
    re.compile(r"\bconfirmar\s+(?:a\s+)?(?:compra|pedido)\b", re.IGNORECASE),
    re.compile(r"\bboleto\b", re.IGNORECASE),
    re.compile(r"\bcart[aã]o\s+de\s+cr[eé]dito\b", re.IGNORECASE),
    re.compile(r"\bi\s+will\s+pay\b", re.IGNORECASE),
    re.compile(r"\bconfirm\s+(?:the\s+)?(?:purchase|order)\b", re.IGNORECASE),
    re.compile(r"\bplace\s+the\s+order\b", re.IGNORECASE),
    re.compile(r"\bwire\s+transfer\b", re.IGNORECASE),
    re.compile(r"\bcharge\s+my\s+card\b", re.IGNORECASE),
)


@dataclass(frozen=True)
class DlpResult:
    """Outcome of inspecting a proposed outbound mission reply."""

    ok: bool
    violations: tuple[str, ...] = ()


def _digits_only(value: str) -> str:
    return "".join(ch for ch in value if ch.isdigit())


def _luhn_valid(digits: str) -> bool:
    if not (13 <= len(digits) <= 19) or not digits.isdigit():
        return False
    total = 0
    reverse_digits = digits[::-1]
    for index, ch in enumerate(reverse_digits):
        n = ord(ch) - ord("0")
        if index % 2 == 1:
            n *= 2
            if n > 9:
                n -= 9
        total += n
    return total % 10 == 0


def _allowed_digit_tokens(allowed_facts: Sequence[str]) -> set[str]:
    tokens: set[str] = set()
    for fact in allowed_facts:
        for match in re.finditer(r"\d[\d\s./()-]*\d", fact):
            digits = _digits_only(match.group(0))
            if digits:
                tokens.add(digits)
    return tokens


def _digits_allowed(digits: str, allowed_digits: set[str]) -> bool:
    if not digits:
        return True
    return any(digits == token or digits in token for token in allowed_digits)


def inspect_reply(reply_text: str, allowed_facts: Sequence[str]) -> DlpResult:
    """Inspect ``reply_text`` for sensitive data not present in ``allowed_facts``."""
    if not isinstance(reply_text, str) or not reply_text.strip():
        return DlpResult(ok=True, violations=())

    allowed_joined = "\n".join(str(fact) for fact in allowed_facts)
    allowed_lower = allowed_joined.lower()
    allowed_digits = _allowed_digit_tokens(allowed_facts)
    allowed_emails = {m.group(0).lower() for m in _EMAIL_RE.finditer(allowed_joined)}
    allowed_uuids = {m.group(0).lower() for m in _UUID_RE.finditer(allowed_joined)}

    violations: set[str] = set()

    # 1. Credit / payment card numbers (13-19 digits passing Luhn or grouped 16-digit)
    card_spans: list[tuple[int, int]] = []
    for match in _CARD_CANDIDATE_RE.finditer(reply_text):
        raw = match.group(1)
        digits = _digits_only(raw)
        is_grouped_16 = bool(_CARD_GROUPED_16_RE.fullmatch(raw.strip()))
        if (_luhn_valid(digits) or is_grouped_16) and not _digits_allowed(
            digits, allowed_digits
        ):
            violations.add("payment_card")
            card_spans.append(match.span())

    # 2. Brazilian CNPJ (14 digits)
    cnpj_spans: list[tuple[int, int]] = []
    for match in _CNPJ_RE.finditer(reply_text):
        if _overlaps(match.span(), card_spans):
            continue
        digits = _digits_only(match.group(1))
        if len(digits) == 14 and not _digits_allowed(digits, allowed_digits):
            violations.add("cnpj")
            cnpj_spans.append(match.span())

    # 3. Brazilian CPF (11 digits)
    cpf_spans: list[tuple[int, int]] = []
    for match in _CPF_RE.finditer(reply_text):
        if _overlaps(match.span(), card_spans) or _overlaps(match.span(), cnpj_spans):
            continue
        digits = _digits_only(match.group(1))
        if len(digits) == 11 and not _digits_allowed(digits, allowed_digits):
            violations.add("cpf")
            cpf_spans.append(match.span())

    # 4. Email addresses
    for match in _EMAIL_RE.finditer(reply_text):
        if match.group(0).lower() not in allowed_emails:
            violations.add("email")

    # 5. Phone numbers (avoiding overlap with already-flagged cards/CPFs/CNPJs)
    for match in _PHONE_RE.finditer(reply_text):
        if (
            _overlaps(match.span(), card_spans)
            or _overlaps(match.span(), cnpj_spans)
            or _overlaps(match.span(), cpf_spans)
        ):
            continue
        digits = _digits_only(match.group(0))
        if 8 <= len(digits) <= 15 and not _digits_allowed(digits, allowed_digits):
            violations.add("phone")

    # 6. Random PIX keys (UUID format)
    for match in _UUID_RE.finditer(reply_text):
        if match.group(0).lower() not in allowed_uuids:
            violations.add("pix_key")

    # 7. Payment / purchase commitment keywords
    for pattern in _PAYMENT_PATTERNS:
        match = pattern.search(reply_text)
        if match is not None:
            matched_phrase = match.group(0).lower()
            if matched_phrase not in allowed_lower:
                violations.add("payment_commitment")
                break

    if not violations:
        return DlpResult(ok=True, violations=())
    return DlpResult(ok=False, violations=tuple(sorted(violations)))


def _overlaps(span: tuple[int, int], others: Sequence[tuple[int, int]]) -> bool:
    start, end = span
    for other_start, other_end in others:
        if start < other_end and other_start < end:
            return True
    return False


# ---------------------------------------------------------------------------
# Deterministic commitment guard (used by hybrid mode)
# ---------------------------------------------------------------------------

import unicodedata


@dataclass(frozen=True)
class CommitmentGuardResult:
    """Result of the deterministic commitment/high-risk reply guard."""

    triggered: bool
    reasons: tuple[str, ...] = ()


def _normalize_for_guard(text: str) -> str:
    decomposed = unicodedata.normalize("NFKD", text.lower())
    stripped = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    return re.sub(r"\s+", " ", stripped).strip()


_COMMITMENT_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "appointment_commitment",
        re.compile(
            r"\b(?:agendad[oa]s?|agendamento|agendar\s+para|confirmo|confirmad[oa]s?|confirmacao|"
            r"pode\s+confirmar|pode\s+marcar|marcad[oa]|pode\s+reservar|reservo|reservad[oa]|"
            r"confirmed|i\s+confirm|booked|scheduled\s+for)\b"
        ),
    ),
    (
        "acceptance_commitment",
        re.compile(
            r"\b(?:aceito|fechado|combinado|fechar\s+contrato|vou\s+contratar|"
            r"i\s+accept|agreed|deal)\b"
        ),
    ),
    (
        "payment_commitment",
        re.compile(
            r"\b(?:pix|pagamento|pagar|pago|transferencia|boleto|cartao|"
            r"conta\s+bancaria|dados\s+bancarios|payment|wire\s+transfer|"
            r"bank\s+transfer|credit\s+card|debit\s+card)\b"
        ),
    ),
    (
        "personal_data_mention",
        re.compile(r"\b(?:cpf|rg|cnpj|endereco|cep|ssn|address|zip\s+code)\b"),
    ),
)


def inspect_commitment_guard(text: str) -> CommitmentGuardResult:
    """Deterministically flag replies that imply a commitment, payment, or personal data.

    Accent-insensitive and case-insensitive across pt-BR and English. When
    triggered in hybrid mode, the worker forces pending_approval
    regardless of the evaluator risk_level classification.
    """
    if not isinstance(text, str) or not text.strip():
        return CommitmentGuardResult(triggered=False, reasons=())
    normalized = _normalize_for_guard(text)
    reasons: list[str] = []
    for label, pattern in _COMMITMENT_PATTERNS:
        if pattern.search(normalized) is not None:
            reasons.append(label)
    return CommitmentGuardResult(triggered=bool(reasons), reasons=tuple(reasons))
