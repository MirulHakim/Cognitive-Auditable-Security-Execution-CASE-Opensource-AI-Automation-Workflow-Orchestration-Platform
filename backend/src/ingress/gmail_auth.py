"""CASE — trustworthy Gmail DKIM/SPF evidence.

The previous adapter read ``Authentication-Results`` from the message headers
and labelled the sender ``WHITELIST_DKIM_SPF`` without checking anything. That
header is attacker-writable: any sender can include their own copy.

Trust rule implemented here:

1. Only the **topmost** ``Authentication-Results`` header is considered. The
   receiving boundary (Gmail's MX) prepends its verdict, so a sender-supplied
   header always appears below it. A later header is never promoted.
2. That header's ``authserv-id`` must be in the configured trusted set
   (``INGRESS_GMAIL_TRUSTED_AUTHSERV``, default ``mx.google.com``).
3. ``dkim=pass`` is required *and* its ``header.d`` must align with the From
   address domain; ``spf=pass`` is required *and* its ``smtp.mailfrom`` (or
   ``smtp.from``) domain must align. Alignment is relaxed DMARC alignment: the
   authenticated domain may be the From domain or a parent of it.
4. Missing, malformed or untrusted evidence is a failure, never a pass.

Limitation (reported, not hidden): this evidence is only as good as the IMAP
boundary that stamps it. Over Gmail IMAP the header is added by Gmail's MX, so
it is trustworthy; against a different IMAP host the trusted authserv-id must
be configured to that host's identity, and a host that does not add the header
cannot be verified at all. The policy fails closed in that case.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Iterable

from ..standardization.adapters.gmail import auth_header_values

DEFAULT_TRUSTED_AUTHSERV = ("mx.google.com",)

REQUIRED_RESULTS = ("dkim", "spf")

# A header looks like:
#   mx.google.com; dkim=pass header.i=@example.com header.d=example.com;
#   spf=pass (google.com: domain of x@example.com designates 1.2.3.4)
#   smtp.mailfrom=example.com; dmarc=pass ...
_METHOD = re.compile(r"^\s*(dkim|spf|dmarc)\s*=\s*([a-zA-Z]+)\s*(.*)$", re.DOTALL)
_PROP = re.compile(r"([a-zA-Z][a-zA-Z0-9_.-]*)\s*=\s*(\"[^\"]*\"|[^\s;]+)")


@dataclass(frozen=True, slots=True)
class GmailAuthEvidence:
    """What was actually verified, for the audit details and the rejection."""

    ok: bool
    reason_code: str
    authserv: str | None = None
    dkim: str | None = None
    spf: str | None = None
    trusted: bool = False


def _domain(value: str | None) -> str | None:
    if not value:
        return None
    text = value.strip().strip('"').strip("<>").lower()
    if "@" in text:
        text = text.rsplit("@", 1)[1]
    return text or None


def aligned(from_domain: str | None, authenticated: str | None) -> bool:
    """Relaxed DMARC alignment: same domain, or authenticated is its parent."""
    if not from_domain or not authenticated:
        return False
    if from_domain == authenticated:
        return True
    return from_domain.endswith(f".{authenticated}")


def parse_auth_results(header: str) -> tuple[str | None, dict[str, tuple[str, dict[str, str]]]]:
    """Split one ``Authentication-Results`` value into (authserv, methods)."""
    segments = [segment for segment in (header or "").split(";") if segment.strip()]
    if not segments:
        return None, {}
    # The first segment is "<authserv-id> [version]".
    authserv = (segments[0].strip().split() or [""])[0].lower() or None
    methods: dict[str, tuple[str, dict[str, str]]] = {}
    for segment in segments[1:]:
        match = _METHOD.match(segment)
        if not match:
            continue
        method = match.group(1).lower()
        result = match.group(2).lower()
        props = {key.lower(): value for key, value in _PROP.findall(match.group(3) or "")}
        methods.setdefault(method, (result, props))
    return authserv, methods


def evaluate_gmail_auth(
    raw: dict[str, Any],
    *,
    from_addr: str,
    trusted_authserv: Iterable[str] = DEFAULT_TRUSTED_AUTHSERV,
    require: Iterable[str] = REQUIRED_RESULTS,
) -> GmailAuthEvidence:
    """Decide whether the receiving boundary authenticated this sender."""
    trusted = {item.strip().lower() for item in trusted_authserv if item and item.strip()}
    required = tuple(item.strip().lower() for item in require if item and item.strip())
    if not trusted or not required:
        # Misconfiguration must not silently turn verification off.
        return GmailAuthEvidence(False, "AUTH_POLICY_INVALID")

    values = auth_header_values(raw)
    if not values:
        return GmailAuthEvidence(False, "AUTH_RESULTS_MISSING")
    topmost = values[0]
    authserv, methods = parse_auth_results(topmost)
    if not authserv or not methods:
        return GmailAuthEvidence(False, "AUTH_RESULTS_MALFORMED", authserv=authserv)
    if authserv not in trusted:
        # A header the receiving boundary did not add is sender-supplied data.
        return GmailAuthEvidence(False, "AUTH_RESULTS_UNTRUSTED", authserv=authserv)

    from_domain = _domain(from_addr)
    dkim_result = methods.get("dkim", (None, {}))[0]
    spf_result = methods.get("spf", (None, {}))[0]

    evidence = GmailAuthEvidence(
        False,
        "AUTH_RESULTS_INCOMPLETE",
        authserv=authserv,
        dkim=dkim_result,
        spf=spf_result,
        trusted=True,
    )

    if "dkim" in required:
        result, props = methods.get("dkim", (None, {}))
        if result != "pass":
            return GmailAuthEvidence(
                False, "DKIM_FAIL", authserv=authserv, dkim=result, spf=spf_result, trusted=True
            )
        signing_domain = _domain(props.get("header.d"))
        if not aligned(from_domain, signing_domain):
            return GmailAuthEvidence(
                False,
                "DKIM_UNALIGNED",
                authserv=authserv,
                dkim=result,
                spf=spf_result,
                trusted=True,
            )

    if "spf" in required:
        result, props = methods.get("spf", (None, {}))
        if result != "pass":
            return GmailAuthEvidence(
                False, "SPF_FAIL", authserv=authserv, dkim=dkim_result, spf=result, trusted=True
            )
        mail_from = _domain(props.get("smtp.mailfrom") or props.get("smtp.from"))
        if not aligned(from_domain, mail_from):
            return GmailAuthEvidence(
                False,
                "SPF_UNALIGNED",
                authserv=authserv,
                dkim=dkim_result,
                spf=result,
                trusted=True,
            )

    return GmailAuthEvidence(
        True,
        "DKIM_SPF_PASS",
        authserv=authserv,
        dkim=dkim_result,
        spf=spf_result,
        trusted=True,
    )


__all__ = [
    "DEFAULT_TRUSTED_AUTHSERV",
    "REQUIRED_RESULTS",
    "GmailAuthEvidence",
    "aligned",
    "parse_auth_results",
    "evaluate_gmail_auth",
]
