"""E-mail EM1: MIME parsing, sender authentication, attachments – offline with ``.eml`` fixtures
(``tests/fixtures/email/make_fixtures.py``)."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest

from stashbot.core.intake import IntakeItem, RestoreError, item_from_json, item_to_json
from stashbot.core.mime import analyzable
from stashbot.sources.email.attachment import (
    DESCRIPTOR_TYPE,
    EmailAttachment,
    attachments_of,
    email_restorer,
)
from stashbot.sources.email.auth import (
    aligned,
    check_sender,
    parse_authentication_results,
    strip_tag,
    trusted_results,
)
from stashbot.sources.email.parse import (
    MAX_TEXT,
    MailTooLargeError,
    ParsedMail,
    html_to_text,
    parse_mail,
)

FIXTURES = Path(__file__).parent / "fixtures" / "email"
ANNA = "anna.beispiel@gmail.com"


def raw(name: str) -> bytes:
    return (FIXTURES / name).read_bytes()


def load(name: str) -> ParsedMail:
    return parse_mail(raw(name))


def names(mail: ParsedMail) -> list[str | None]:
    return [a.file_name for a in mail.attachments]


# --- parsing -------------------------------------------------------------------------------------


def test_gmail_forward() -> None:
    mail = load("gmail_forward.eml")
    assert mail.message_id == "<CAF0wd-4711@mail.gmail.com>"
    assert mail.subject == "Fwd: Ihre Rechnung Nr. 4711"
    assert mail.sender == ANNA  # lowercased
    assert mail.sent_at == datetime(2026, 12, 10, 17, 11, 58, tzinfo=UTC)
    assert names(mail) == ["Rechnung_4711.pdf"]
    assert mail.attachments[0].mime == "application/pdf"
    assert "Bestellung 4711 ueber 49,90 EUR" in mail.text
    assert "<div>" not in mail.text  # text/plain preferred over HTML
    assert mail.text.count("49,90") == 1
    assert mail.caption().startswith("Fwd: Ihre Rechnung Nr. 4711\n\n---------- Forwarded")
    assert len(mail.auth_results) == 1


def test_outlook_forward_as_attachment() -> None:
    """message/rfc822: the inner mail's PDF and its HTML-only text are found."""
    mail = load("outlook_rfc822.eml")
    assert names(mail) == ["Abschlag_12.pdf"]
    assert mail.text == "Bitte buchen.\n\nIhr Abschlag für Dezember: 85,00 €"
    assert mail.sender == "anna@outlook.example"  # the forwarder, not the inner sender


def test_html_only_becomes_text() -> None:
    mail = load("html_only.eml")
    assert mail.attachments == ()
    assert mail.subject == "Fwd: Bestellbestätigung"
    assert mail.text == "Danke für Ihre Bestellung\n\nKaffee 12,99 €\n\nSumme: 12,99 €"
    assert "alert" not in mail.text and "color" not in mail.text and "Shop" not in mail.text
    assert "tracker" not in mail.text
    assert mail.text_receipt() == "Fwd: Bestellbestätigung\n\n" + mail.text


def test_inline_logo_and_small_images_skipped() -> None:
    mail = load("logo_inline.eml")
    assert names(mail) == ["IMG_2041.jpg"]
    assert mail.attachments[0].mime == "image/jpeg"
    assert sorted(mail.skipped) == ["inline_image", "small_image"]


def test_terms_invites_and_signatures_skipped() -> None:
    mail = load("pdf_agb.eml")
    assert names(mail) == ["Rechnung_2026-118.pdf"]
    assert sorted(mail.skipped) == ["boilerplate", "boilerplate", "ignored", "ignored"]


def test_zip_is_not_opened() -> None:
    mail = load("zip.eml")
    assert mail.attachments == () and mail.has_archive
    assert mail.text == "Alle Belege vom Monat."


def test_encoded_names_and_content_sniffing() -> None:
    mail = load("umlauts.eml")
    assert mail.subject == "Fwd: Rechnung für Möbel Grün & Söhne"
    assert mail.sender == ANNA
    assert mail.text == "Grüße, die Möbel-Rechnung."
    # RFC 2231 name; octet-stream header but PDF content
    assert mail.attachments[0].file_name == "Rechnung_Möbel_Grün.pdf"
    # named .jpg, declared image/jpeg – the content is a PDF, and that counts
    assert mail.attachments[1].file_name == "Quittung Küche.jpg"
    assert [a.mime for a in mail.attachments] == ["application/pdf", "application/pdf"]
    assert mail.skipped == ("unsupported",)  # the .docx


def test_size_limit() -> None:
    data = raw("logo_inline.eml")
    with pytest.raises(MailTooLargeError, match="größer als 0 MB"):
        parse_mail(data, max_bytes=100_000)
    assert parse_mail(data, max_bytes=len(data)).size == len(data)


def test_fallbacks_for_broken_headers() -> None:
    mail = parse_mail(b"From: a@x.example, b@y.example\r\nSubject: hi\r\n\r\nText")
    assert mail.message_id.startswith("sha256:") and len(mail.message_id) == 71
    assert mail.sender is None  # two senders: no unique address
    assert mail.sent_at is None
    assert parse_mail(b"Subject: x\r\n\r\n").sender is None
    assert parse_mail(b"From: <a@x.example>\r\nDate: kaputt\r\n\r\n").sent_at is None


def test_text_is_cut() -> None:
    body = ("Zeile mit Inhalt\n" * 3000).encode()
    mail = parse_mail(b"From: a@x.example\r\nContent-Type: text/plain\r\n\r\n" + body)
    assert len(mail.text) == MAX_TEXT
    assert len(mail.caption()) <= 2_000


def test_path_in_file_name_removed() -> None:
    mail = parse_mail(
        b"From: a@x.example\r\nContent-Type: application/pdf\r\n"
        b'Content-Disposition: attachment; filename="..\\\\..\\\\evil/../x.pdf"\r\n\r\n%PDF-1.4 x'
    )
    assert names(mail) == ["x.pdf"]


def test_html_to_text_tables_and_entities() -> None:
    html = "<table><tr><th>A</th><th>B</th></tr><tr><td>1&amp;2</td><td>3</td></tr></table>"
    assert html_to_text(html) == "A B\n1&2 3"
    assert html_to_text("<p>a<br>b</p><style>x</style>") == "a\nb"


# --- authentication ------------------------------------------------------------------------------


def verdict(name: str, *, allowed: tuple[str, ...] = (ANNA,), require: bool = True) -> str:
    mail = load(name)
    result = check_sender(
        mail.sender,
        mail.auth_results,
        allowed_senders=allowed,
        trusted_authserv_id="mx.google.com",
        require_auth=require,
    )
    return "ok" if result.ok else str(result.reason)


def test_genuine_forwards_pass() -> None:
    assert verdict("gmail_forward.eml") == "ok"
    assert verdict("gmail_forward.eml", allowed=(" Anna.Beispiel@GMAIL.com ",)) == "ok"
    assert verdict("outlook_rfc822.eml", allowed=("anna@outlook.example",)) == "ok"


def test_sender_not_on_the_list() -> None:
    assert verdict("gmail_forward.eml", allowed=("someone@gmail.com",)) == "sender_not_allowed"
    assert verdict("gmail_forward.eml", allowed=()) == "sender_not_allowed"


def test_automatic_forward_by_an_allowed_sender_passes() -> None:
    mail = load("gmail_autoforward.eml")
    assert mail.sender == "rechnung@moebel-shop.example"
    args = {"allowed_senders": [ANNA], "trusted_authserv_id": "mx.google.com"}
    result = check_sender(mail.sender, mail.auth_results, **args)
    assert result.ok and result.forwarded
    direct = check_sender(ANNA, load("gmail_forward.eml").auth_results, **args)
    assert direct.ok and not direct.forwarded


def test_automatic_forward_needs_verified_envelope_and_genuine_content() -> None:
    shop = "rechnung@moebel-shop.example"
    args = {"allowed_senders": [ANNA], "trusted_authserv_id": "mx.google.com"}
    good_dkim = (
        "dkim=pass header.i=@moebel-shop.example; dmarc=pass header.from=moebel-shop.example"
    )

    def check(spf: str, dkim: str = good_dkim, **kw: object) -> str:
        headers = (f"mx.google.com; {spf}; {dkim}",)
        result = check_sender(shop, headers, **{**args, **kw})  # type: ignore[arg-type]
        return "ok" if result.ok else str(result.reason)

    assert check("spf=pass smtp.mailfrom=anna.beispiel+caf_=x=gmail.com@gmail.com") == "ok"
    assert check("spf=pass smtp.mailfrom=anna.beispiel@gmail.com") == "ok"
    # envelope of someone else, SPF not passed, or no envelope at all
    assert check("spf=pass smtp.mailfrom=mallory@gmail.com") == "sender_not_allowed"
    assert check("spf=softfail smtp.mailfrom=anna.beispiel@gmail.com") == "sender_not_allowed"
    assert check("spf=pass smtp.mailfrom=gmail.com") == "sender_not_allowed"
    # forwarded by Anna, but the shop's signature is broken → content not genuine
    assert (
        check("spf=pass smtp.mailfrom=anna.beispiel@gmail.com", "dkim=fail; dmarc=fail")
        == "auth_failed"
    )
    # without the auth check there is no proof of forwarding
    assert (
        check("spf=pass smtp.mailfrom=anna.beispiel@gmail.com", require_auth=False)
        == "sender_not_allowed"
    )


def test_forwarded_for_header_alone_does_not_count() -> None:
    raw = (FIXTURES / "gmail_autoforward.eml").read_bytes()
    forged = raw.replace(b'smtp.mailfrom="anna.beispiel+caf_', b'smtp.mailfrom="mallory+caf_')
    assert forged != raw
    mail = parse_mail(forged)
    result = check_sender(
        mail.sender, mail.auth_results, allowed_senders=[ANNA], trusted_authserv_id="mx.google.com"
    )
    assert result.reason == "sender_not_allowed"


def test_strip_tag() -> None:
    assert strip_tag("Anna.Beispiel+caf_=bot=gmail.com@GMail.com") == "anna.beispiel@gmail.com"
    assert strip_tag("<anna@x.de>") == "anna@x.de"


def test_forged_sender_rejected() -> None:
    assert verdict("forged_dkim_fail.eml") == "auth_failed"


def test_forged_header_below_the_real_one_is_ignored() -> None:
    mail = load("forged_second_header.eml")
    assert len(mail.auth_results) == 2
    assert verdict("forged_second_header.eml") == "auth_failed"


def test_missing_or_foreign_auth_results() -> None:
    no_header = parse_mail(b"From: anna.beispiel@gmail.com\r\n\r\nx")
    args = {"allowed_senders": [ANNA], "trusted_authserv_id": "mx.google.com"}
    assert check_sender(no_header.sender, (), **args).reason == "no_auth_results"
    foreign = ("mx.evil.example; dkim=pass header.d=gmail.com; dmarc=pass header.from=gmail.com",)
    assert check_sender(ANNA, foreign, **args).reason == "no_auth_results"
    assert check_sender(ANNA, (), require_auth=False, **args).ok  # allowlist only
    assert check_sender(None, (), **args).reason == "no_sender"
    assert check_sender(None, (), **args).text == "kein eindeutiger Absender"


def test_dkim_must_align_with_the_sender() -> None:
    args = {"allowed_senders": [ANNA], "trusted_authserv_id": "mx.google.com"}
    other = ("mx.google.com; dkim=pass header.d=sendgrid.net; dmarc=none",)
    assert check_sender(ANNA, other, **args).reason == "auth_failed"
    own = ("mx.google.com; dkim=pass header.i=@gmail.com; dmarc=none",)
    assert check_sender(ANNA, own, **args).ok
    dmarc_other = ("mx.google.com; dmarc=pass header.from=evil.example",)
    assert check_sender(ANNA, dmarc_other, **args).reason == "auth_failed"


def test_parse_authentication_results() -> None:
    parsed = parse_authentication_results(
        "mx.google.com 1; dkim=pass (comment; with=semicolon) header.d=Example.COM;"
        ' spf=neutral smtp.mailfrom="x@y"; dmarc/1=pass header.from=example.com'
    )
    assert parsed is not None and parsed.authserv_id == "mx.google.com"
    assert [(r.method, r.result) for r in parsed.results] == [
        ("dkim", "pass"),
        ("spf", "neutral"),
        ("dmarc", "pass"),
    ]
    assert parsed.results[0].props == {"header.d": "example.com"}
    assert parsed.results[1].props == {"smtp.mailfrom": "x@y"}
    assert parse_authentication_results("   ") is None
    none = parse_authentication_results("mx.google.com; none")
    assert none is not None and none.results == ()
    assert trusted_results(["a; dkim=pass", "MX.Google.com; dkim=fail"], "mx.google.com")


def test_alignment() -> None:
    assert aligned("gmail.com", "gmail.com")
    assert aligned("mail.shop.example", "shop.example")
    assert aligned("shop.example", "@shop.example")
    assert not aligned("shop.example", "mail.shop.example")
    assert not aligned("evilshop.example", "shop.example")
    assert not aligned("shop.example", "")


# --- attachments ---------------------------------------------------------------------------------


async def test_email_attachment_protocol() -> None:
    mail = load("umlauts.eml")
    first, second = attachments_of(mail.attachments, "m42")
    assert (first.kind, first.mime, first.size) == ("document", "application/pdf", 68)
    assert analyzable(first.kind, first.mime)
    data = await first.fetch()
    assert isinstance(data, bytearray) and data.startswith(b"%PDF")
    data[0] = 0
    assert (await first.fetch()).startswith(b"%PDF")  # a fresh copy each time
    assert second.descriptor() == {"type": DESCRIPTOR_TYPE, "mail": "m42", "index": 1}
    assert "Küche" not in str(second.descriptor())  # no names, no content


def test_pending_item_round_trip() -> None:
    mail = load("gmail_forward.eml")
    stored = {"m1": raw("gmail_forward.eml")}
    item = IntakeItem(
        source="email",
        chat_id=1,
        message_ids=(),
        received_at=datetime(2026, 12, 10, 9, 0, tzinfo=UTC),
        text=mail.caption(),
        attachments=attachments_of(mail.attachments, "m1"),
    )
    restorers = {DESCRIPTOR_TYPE: email_restorer(lambda key: stored[key])}
    back = item_from_json(item_to_json(item), restorers)
    (attachment,) = back.attachments
    assert isinstance(attachment, EmailAttachment)
    assert attachment.part == mail.attachments[0]
    with pytest.raises(RestoreError, match="nicht mehr vorhanden"):
        email_restorer(lambda key: stored[key])({"type": "email", "mail": "gone", "index": 0})
    with pytest.raises(RestoreError, match="nicht mehr in der Mail"):
        email_restorer(lambda key: stored[key])({"type": "email", "mail": "m1", "index": 5})


def test_parser_does_not_log(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level("DEBUG")
    for name in FIXTURES.glob("*.eml"):
        parse_mail(name.read_bytes())
    assert caplog.records == []
