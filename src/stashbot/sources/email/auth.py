"""Who may deliver mail (docs/plans/email-intake.md §3.2, E-M2).

``From:`` is trivial to forge, so it only counts together with the verdict of the receiving
server: the **topmost** ``Authentication-Results`` header whose authserv-id is the trusted one
(e.g. ``mx.google.com``). Headers further down may come from the sender and are ignored.
Required: ``dmarc=pass`` or ``dkim=pass`` with a signing domain aligned to the sender's domain.

Automatic forwarding (e.g. a Gmail filter) keeps the shop in ``From:``. Such a mail is accepted
too if our server confirms that *you* forwarded it – ``spf=pass`` for an envelope sender
(``smtp.mailfrom``, Gmail: ``you+caf_=bot=gmail.com@gmail.com``) that is on the list once the
``+tag`` is removed – and the original sender's DKIM/DMARC passes, so the content is genuine.
Headers like ``X-Forwarded-For`` are written by the sender and never count.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from typing import Literal

RejectReason = Literal["no_sender", "sender_not_allowed", "no_auth_results", "auth_failed"]

REASON_TEXT: dict[RejectReason, str] = {
    "no_sender": "kein eindeutiger Absender",
    "sender_not_allowed": "Absender nicht erlaubt",
    "no_auth_results": "Authentifizierung fehlt",
    "auth_failed": "Authentifizierung fehlgeschlagen",
}


@dataclass(frozen=True)
class AuthResult:
    method: str  # dkim, dmarc, spf, …
    result: str  # pass, fail, none, …
    props: dict[str, str] = field(default_factory=dict)  # header.d, header.from, …


@dataclass(frozen=True)
class AuthenticationResults:
    authserv_id: str
    results: tuple[AuthResult, ...]


@dataclass(frozen=True)
class Verdict:
    ok: bool
    reason: RejectReason | None = None
    forwarded: bool = False  # accepted as forwarded by an allowed sender (envelope check)

    @property
    def text(self) -> str:
        return REASON_TEXT[self.reason] if self.reason else "ok"


def _strip_comments(value: str) -> str:
    """Remove RFC 5322 comments ``( … )`` (they may contain ``;`` and ``=``)."""
    out: list[str] = []
    depth = 0
    quoted = False
    escaped = False
    for ch in value:
        if escaped:
            escaped = False
            if depth == 0:
                out.append(ch)
            continue
        if ch == "\\":
            escaped = True
            if depth == 0:
                out.append(ch)
            continue
        if ch == '"' and depth == 0:
            quoted = not quoted
        elif not quoted and ch == "(":
            depth += 1
            continue
        elif not quoted and ch == ")" and depth:
            depth -= 1
            continue
        if depth == 0:
            out.append(ch)
    return "".join(out)


def parse_authentication_results(value: str) -> AuthenticationResults | None:
    """RFC 8601 header → authserv-id and the method results; None if unparsable."""
    segments = [s.strip() for s in _strip_comments(" ".join(value.split())).split(";")]
    if not segments or not segments[0]:
        return None
    authserv_id = segments[0].split()[0].lower()
    results = []
    for segment in segments[1:]:
        tokens = segment.split()
        if not tokens or "=" not in tokens[0]:
            continue  # "none" or garbage
        method, result = tokens[0].split("=", 1)
        props: dict[str, str] = {}
        for token in tokens[1:]:
            if "=" in token:
                key, val = token.split("=", 1)
                props[key.lower()] = val.strip('"').lower()
        results.append(AuthResult(method.split("/")[0].lower(), result.lower(), props))
    return AuthenticationResults(authserv_id, tuple(results))


def _domain(value: str) -> str:
    return value.rsplit("@", 1)[-1].strip().strip(".").lower()


def aligned(sender_domain: str, signing_domain: str) -> bool:
    """Relaxed alignment: same domain or the sender is a subdomain of the signer."""
    signing = _domain(signing_domain)
    return bool(signing) and (sender_domain == signing or sender_domain.endswith("." + signing))


def authenticated(results: AuthenticationResults, sender: str) -> bool:
    domain = _domain(sender)
    for r in results.results:
        if r.result != "pass":
            continue
        if r.method == "dmarc":
            header_from = r.props.get("header.from")
            if header_from is None or aligned(domain, header_from):
                return True
        if r.method == "dkim":
            signer = r.props.get("header.d") or r.props.get("header.i")
            if signer and aligned(domain, signer):
                return True
    return False


def strip_tag(address: str) -> str:
    """``anna+caf_=bot=gmail.com@gmail.com`` → ``anna@gmail.com`` (lowercase)."""
    local, at, domain = address.strip().strip("<>").lower().rpartition("@")
    if not at:
        return address.strip().lower()
    return f"{local.split('+', 1)[0]}@{domain}"


def forwarded_by(results: AuthenticationResults, allowed: Iterable[str]) -> bool:
    """Our server saw an SPF-verified envelope sender that is on the list."""
    wanted = set(allowed)
    for r in results.results:
        if r.method == "spf" and r.result == "pass":
            mail_from = r.props.get("smtp.mailfrom", "")
            if "@" in mail_from and strip_tag(mail_from) in wanted:
                return True
    return False


def trusted_results(headers: Sequence[str], authserv_id: str) -> AuthenticationResults | None:
    """The topmost header of our own receiving server; anything below it is ignored."""
    wanted = authserv_id.strip().lower()
    for value in headers:
        parsed = parse_authentication_results(value)
        if parsed is not None and parsed.authserv_id == wanted:
            return parsed
    return None


def check_sender(
    sender: str | None,
    auth_headers: Sequence[str],
    *,
    allowed_senders: Iterable[str],
    trusted_authserv_id: str,
    require_auth: bool = True,
) -> Verdict:
    if not sender:
        return Verdict(False, "no_sender")
    allowed = {a.strip().lower() for a in allowed_senders if a.strip()}
    direct = sender.strip().lower() in allowed
    if direct and not require_auth:
        return Verdict(True)
    results = trusted_results(auth_headers, trusted_authserv_id) if require_auth else None
    if direct:
        if results is None:
            return Verdict(False, "no_auth_results")
        if not authenticated(results, sender):
            return Verdict(False, "auth_failed")
        return Verdict(True)
    # Not on the list: only an automatic forward by an allowed sender (needs require_auth).
    if results is None or not forwarded_by(results, allowed):
        return Verdict(False, "sender_not_allowed")
    if not authenticated(results, sender):
        return Verdict(False, "auth_failed")
    return Verdict(True, forwarded=True)
