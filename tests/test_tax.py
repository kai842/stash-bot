"""Tax marks: review card (🧾), corrections, booking, web form/filter, yearly ZIP export."""

from __future__ import annotations

import csv
import io
import zipfile
from collections.abc import AsyncIterator
from pathlib import Path

import httpx
import pytest
from pydantic import ValidationError

from stashbot.ai.client import LLMRequest, LLMResponse, Usage
from stashbot.clock import FrozenClock
from stashbot.config import FinanceSettings
from stashbot.core.db import Database
from stashbot.core.intake import BotMessageRef
from stashbot.core.migrations import apply_migrations
from stashbot.modules.finance.schema import FINANCE_MIGRATIONS
from stashbot.web.app import create_app
from stashbot.web.finance.data import TxRow
from stashbot.web.finance.tax_export import ExportFile, build_tax_zip, file_stem, safe_part
from tests.fakes import deliver, make_item
from tests.test_finance_review import Env, build, callbacks, inbox, patches
from tests.test_web import ORIGIN, Web, make_settings


@pytest.fixture
async def fenv(core_db: Database, clock: FrozenClock, tmp_path: Path) -> AsyncIterator[Env]:
    env = await build(core_db, clock, tmp_path)
    yield env
    await env.dispatcher.shutdown()


@pytest.fixture
async def site(core_db: Database, clock: FrozenClock, tmp_path: Path) -> AsyncIterator[Web]:
    await apply_migrations(core_db, FINANCE_MIGRATIONS, clock)
    app = create_app(make_settings(tmp_path), db=core_db, clock=clock)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url=ORIGIN, headers={"origin": ORIGIN}
    ) as client:
        site = Web(client, core_db, clock, tmp_path / "data")
        assert (await site.login()).status_code == 303
        yield site


# --- config ----------------------------------------------------------------------------------


def test_tax_tags_config() -> None:
    settings = FinanceSettings(tax_tags=["  Handwerker ", "Spende"])
    assert settings.tax_tags == ["Handwerker", "Spende"]
    assert settings.tax_tag("handwerker") == "Handwerker" and settings.tax_tag("x") is None
    assert "Werbungskosten" in FinanceSettings().tax_tags
    for bad in ([], ["a", "A"], ["x" * 25], [""], [f"t{i}" for i in range(13)]):
        with pytest.raises(ValidationError):
            FinanceSettings(tax_tags=bad)


# --- review card -----------------------------------------------------------------------------


async def test_tax_button_marks_keeps_file_and_books(fenv: Env) -> None:
    env = fenv
    rid = await env.analysed()
    await env.command("review")
    card = await env.card_id(rid)
    assert f"fr:s:{rid}" in callbacks(env.keyboard_of(card))
    await env.press(f"fr:s:{rid}", card)
    picker = callbacks(env.keyboard_of(card))
    assert f"fr:st:{rid}:1" in picker and f"fr:sx:{rid}" not in picker
    answer = await env.press(f"fr:st:{rid}:1", card)  # Handwerker
    assert answer == "🧾 Handwerker – Beleg wird behalten."
    receipt = await env.receipt(rid)
    assert receipt.tax_tag == "Handwerker"
    text = env.text_of(card)
    assert "🧾 Steuer: Handwerker" in text and "📌 Beleg wird archiviert" in text
    assert await env.press(f"fr:st:{rid}:99", card) == "Markierung gibt es nicht (mehr)."

    result = await env.finance.ledger.confirm(rid)
    assert result.kept_file and inbox(env) == []
    tag = await env.db.fetch_value(
        "SELECT tax_tag FROM transactions WHERE id = ?", (result.transaction_id,)
    )
    assert tag == "Handwerker"


async def test_tax_mark_can_be_removed_and_keep_override_wins(fenv: Env) -> None:
    env = fenv
    rid = await env.analysed(tax_tag="Spende")
    await env.command("review")
    card = await env.card_id(rid)
    await env.press(f"fr:s:{rid}", card)
    assert f"fr:sx:{rid}" in callbacks(env.keyboard_of(card))
    assert await env.press(f"fr:sx:{rid}", card) == "Steuer-Markierung entfernt."
    assert (await env.receipt(rid)).tax_tag is None
    await env.finance.repo.update_receipt(rid, tax_tag="Spende", keep_file_override=0)
    receipt = await env.receipt(rid)
    assert not receipt.keep_file(None)  # explicit "do not keep" wins


async def test_quick_tax_correction_needs_no_ai(fenv: Env) -> None:
    env = fenv
    rid = await env.analysed()
    await env.command("review")
    await deliver(env.dispatcher, make_item("#1 Steuer handwerker", message_id=95))
    assert (await env.receipt(rid)).tax_tag == "Handwerker"
    assert "Geändert: Steuer: Handwerker" in env.messenger.sent[-1].text
    await deliver(env.dispatcher, make_item("#1 keine Steuer", message_id=96))
    assert (await env.receipt(rid)).tax_tag is None
    assert env.llm.calls == 0


async def test_ai_correction_sets_a_known_tax_mark(fenv: Env) -> None:
    env = fenv
    rid = await env.analysed()
    await env.command("review")
    seen: list[LLMRequest] = []

    def respond(request: LLMRequest) -> LLMResponse:
        seen.append(request)
        return LLMResponse(patches({"ref": 1, "tax_tag": "Krankheitskosten"}), Usage(10, 5))

    env.llm.respond = respond
    ref = BotMessageRef("finance", "review_card", rid)
    await env.reply("Das war die Brille, für die Steuer", ref)
    assert (await env.receipt(rid)).tax_tag == "Krankheitskosten"
    assert '"steuer_markierungen": ["Werbungskosten"' in seen[0].parts[0].text  # type: ignore[union-attr]

    env.llm.respond = lambda request: LLMResponse(  # type: ignore[assignment]
        patches({"ref": 1, "tax_tag": "Erfunden", "notes_append": "x"}), Usage(10, 5)
    )
    await env.reply("Steuer Erfunden", ref, message_id=91)
    assert (await env.receipt(rid)).tax_tag == "Krankheitskosten"  # unknown mark ignored
    env.llm.respond = lambda request: LLMResponse(  # type: ignore[assignment]
        patches({"ref": 1, "tax_tag": "keine"}), Usage(10, 5)
    )
    await env.reply("doch nicht absetzbar", ref, message_id=92)
    assert (await env.receipt(rid)).tax_tag is None


# --- ZIP builder -----------------------------------------------------------------------------


def row(tx_id: int, **values: object) -> TxRow:
    base: dict[str, object] = {
        "id": tx_id,
        "type": "expense",
        "amount_cents": 8990,
        "currency": "EUR",
        "transaction_date": "2026-03-14",
        "merchant_or_party": "Baumarkt",
        "short_title": "Silikon",
        "notes": None,
        "ai_notes": None,
        "category_id": None,
        "category_label": "🏠 Wohnen",
        "source": "telegram",
        "files": 1,
        "tax_tag": "Handwerker",
    }
    base.update(values)
    return TxRow(**base)  # type: ignore[arg-type]


def test_safe_names() -> None:
    assert safe_part('A/B: "C"?', "x") == "A-B-C"
    assert safe_part("  ", "Beleg") == "Beleg" and safe_part("..", "x") == "x"
    assert file_stem(row(1, merchant_or_party=None, short_title="Spende Tierheim")) == (
        "2026-03-14_Spende-Tierheim_89,90"
    )


def test_build_tax_zip(tmp_path: Path) -> None:
    pdf = tmp_path / "a.pdf"
    pdf.write_bytes(b"%PDF-1.7")
    jpg = tmp_path / "b.jpg"
    jpg.write_bytes(b"\xff\xd8\xff")
    files = {
        1: [ExportFile(pdf, "application/pdf")],
        2: [ExportFile(pdf, "application/pdf"), ExportFile(jpg, "image/jpeg")],
        3: [ExportFile(tmp_path / "gone.pdf", "application/pdf")],
    }
    rows = [
        row(1),
        row(2),  # same name as 1 → suffix
        row(3, tax_tag="Spende", merchant_or_party="=cmd", amount_cents=5000),
        row(4, tax_tag="Spende", files=0),
    ]
    target = tmp_path / "out.zip"
    result = build_tax_zip(target, 2026, rows, lambda tx_id: files.get(tx_id, []))
    assert (result.transactions, result.files, result.missing) == (4, 3, 1)
    with zipfile.ZipFile(target) as archive:
        assert set(archive.namelist()) == {
            "Steuer-2026/Handwerker/2026-03-14_Baumarkt_89,90.pdf",
            "Steuer-2026/Handwerker/2026-03-14_Baumarkt_89,90_2.pdf",
            "Steuer-2026/Handwerker/2026-03-14_Baumarkt_89,90.jpg",
            "Steuer-2026/Übersicht.csv",
        }
        text = archive.read("Steuer-2026/Übersicht.csv").decode("utf-8-sig")
    lines = list(csv.reader(io.StringIO(text), delimiter=";"))
    assert lines[0][:3] == ["ID", "Datum", "Steuer"]
    assert lines[1][1:6] == ["14.03.2026", "Handwerker", "Ausgabe", "89,90", "EUR"]
    assert lines[2][-1] == (
        "Handwerker/2026-03-14_Baumarkt_89,90_2.pdf | Handwerker/2026-03-14_Baumarkt_89,90.jpg"
    )
    assert lines[3][7] == "'=cmd" and lines[3][-1] == "(Datei fehlt)"
    assert lines[4][-1] == "(kein Beleg)"


# --- web -------------------------------------------------------------------------------------


async def test_web_form_filter_and_tax_page(site: Web) -> None:
    web = site
    tx = await web.tx(transaction_date="2026-03-14")
    other = await web.tx(transaction_date="2026-04-01", short_title="Anderes")
    form = await web.client.get(f"/transactions/{tx}")
    assert "🧾 Handwerker" in form.text
    response = await web.post(
        f"/transactions/{tx}",
        {
            "type": "expense",
            "amount": "89,90",
            "currency": "EUR",
            "transaction_date": "2026-03-14",
            "short_title": "Silikon",
            "merchant_or_party": "Baumarkt",
            "tax_tag": "Handwerker",
        },
    )
    assert response.status_code == 303
    assert await web.db.fetch_value("SELECT tax_tag FROM transactions WHERE id = ?", (tx,)) == (
        "Handwerker"
    )
    bad = await web.post(
        f"/transactions/{other}",
        {
            "type": "expense",
            "amount": "1",
            "transaction_date": "2026-04-01",
            "short_title": "x",
            "tax_tag": "Erfunden",
        },
    )
    assert bad.status_code == 400 and "Steuer-Markierung gibt es nicht." in bad.text

    rows = await web.client.get("/transactions/rows?tax=*")
    assert "Silikon" in rows.text and "Anderes" not in rows.text and "🧾" in rows.text
    rows = await web.client.get("/transactions/rows?tax=Spende")
    assert "Silikon" not in rows.text

    page = await web.client.get("/tax?year=2026")
    assert page.status_code == 200
    assert "🧾 Handwerker" in page.text and "89,90" in page.text
    assert "ohne Beleg" in page.text and "/tax/2026.zip" in page.text
    empty = await web.client.get("/tax?year=2019")
    assert "Keine Buchungen mit Steuer-Markierung in 2019." in empty.text


async def test_web_zip_download(site: Web) -> None:
    web = site
    tx = await web.tx(transaction_date="2026-03-14", tax_tag="Spende", merchant_or_party="Tierheim")
    archive_dir = web.data_dir / "finance" / "archive" / "2026" / "03"
    archive_dir.mkdir(parents=True)
    (archive_dir / "t1.pdf").write_bytes(b"%PDF-1.7 receipt")
    await web.db.execute(
        "INSERT INTO attachments (transaction_id, storage, file_path, mime, size_bytes, sha256,"
        " created_at) VALUES (?, 'archive', 'archive/2026/03/t1.pdf', 'application/pdf', 16,"
        " 'x', 'x')",
        (tx,),
    )
    response = await web.client.get("/tax/2026.zip")
    assert response.status_code == 200
    assert response.headers["content-type"] == "application/zip"
    assert "stashbot-steuer-2026.zip" in response.headers["content-disposition"]
    with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
        assert "Steuer-2026/Spende/2026-03-14_Tierheim_14,50.pdf" in archive.namelist()
    assert not list((web.data_dir / "tmp").glob("tax-export-*"))  # removed after sending
    assert (await web.client.get("/tax/1999.zip")).status_code == 404
    web.client.cookies.clear()
    assert (await web.client.get("/tax/2026.zip")).status_code in (302, 303, 401)
