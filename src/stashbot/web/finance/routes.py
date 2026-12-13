"""Finance pages of the web app (PLAN.md §8)."""

from __future__ import annotations

import asyncio
import calendar
import csv
import io
import logging
import os
import re
import tempfile
from datetime import date
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from starlette.background import BackgroundTask
from starlette.datastructures import FormData, UploadFile
from starlette.responses import FileResponse, Response

from stashbot.ai.usage import UsageRecorder, by_module, combine, usage_label
from stashbot.backup_monitor import describe, evaluate
from stashbot.core.mime import sniff_mime
from stashbot.core.money import AmountError, parse_amount
from stashbot.modules.finance.files import UnsafePathError, sha256_hex
from stashbot.modules.finance.models import TYPE_LABELS
from stashbot.modules.finance.repo import CategoryNameError, clean_category_name
from stashbot.web.app import CsrfForm, WebState, render, require_session, state
from stashbot.web.charts import category_rows, meter, month_label, monthly_bars
from stashbot.web.finance.data import (
    ANY_TAX,
    CategoryRow,
    Filters,
    shift_month,
    valid_month,
)
from stashbot.web.finance.tax_export import ExportFile, ExportResult, build_tax_zip

log = logging.getLogger(__name__)

router = APIRouter(dependencies=[Depends(require_session)])

MAX_UPLOAD_BYTES = 20 * 1024 * 1024
INLINE_MIMES = frozenset(
    {"image/jpeg", "image/png", "image/webp", "application/pdf", "audio/ogg", "audio/mpeg"}
)
COLOR_RE = re.compile(r"^#[0-9a-fA-F]{6}$")
MESSAGES = {
    "saved": "Gespeichert.",
    "created": "Angelegt.",
    "deleted": "Gelöscht.",
    "archived": "Archiviert.",
    "restored": "Wiederhergestellt.",
    "in_use": "Kategorie hat Buchungen – bitte archivieren statt löschen.",
}
APPLIES_LABELS = {"expense": "Ausgaben", "income": "Einnahmen", "both": "Beides"}
CSV_INJECTION = ("=", "+", "-", "@", "\t", "\r")


def _int(value: Any) -> int | None:
    try:
        return int(str(value))
    except (TypeError, ValueError):
        return None


def _date(value: Any) -> str | None:
    try:
        return date.fromisoformat(str(value)).isoformat() if value else None
    except ValueError:
        return None


def _filters(params: Any) -> Filters:
    return Filters(
        q=str(params.get("q", ""))[:200],
        date_from=_date(params.get("from")),
        date_to=_date(params.get("to")),
        type=params.get("type") if params.get("type") in ("expense", "income") else None,
        category_id=_int(params.get("category")),
        has_file=params.get("has_file") == "1",
        tax=str(params.get("tax", ""))[:40] or None,
    )


def _local_today(web: WebState) -> date:
    return web.finance.today(web.settings.storage.tz)


def _delta(current: int, previous: int) -> dict[str, Any]:
    pct = None if previous == 0 else (current - previous) / abs(previous) * 100
    return {"abs": current - previous, "pct": pct}


# --- dashboard ---------------------------------------------------------------------------------


@router.get("/", response_class=HTMLResponse)
async def dashboard(request: Request, month: str | None = None) -> HTMLResponse:
    web = state(request)
    current = valid_month(month, _local_today(web).strftime("%Y-%m"))
    data = web.finance
    summary = await data.month_summary(current)
    previous = await data.month_summary(shift_month(current, -1))
    queue = await data.queue_counts()
    series = await data.monthly_series(current)
    return render(
        request,
        "finance/dashboard.html",
        active="dashboard",
        month=current,
        month_title=month_label(current, with_year=True),
        month_end=f"{current}-{calendar.monthrange(int(current[:4]), int(current[5:]))[1]:02d}",
        chart=monthly_bars(series, data.currency, css_class="wide"),
        chart_small=monthly_bars(series[-6:], data.currency, width=380, css_class="small"),
        series=[{**s, "label": month_label(s["month"], with_year=True)} for s in series],
        category_rows=category_rows(await data.expenses_by_category(current)),
        meter=meter,
        prev_month=shift_month(current, -1),
        next_month=shift_month(current, 1),
        summary=summary,
        previous=previous,
        deltas={
            "income": _delta(summary.income, previous.income),
            "expense": _delta(summary.expense, previous.expense),
            "balance": _delta(summary.balance, previous.balance),
        },
        open_review=queue["awaiting_review"] + queue["analysis_failed"],
        currency=data.currency,
    )


# --- transactions ------------------------------------------------------------------------------


@router.get("/transactions", response_class=HTMLResponse)
async def transactions(request: Request, page: int = 0) -> HTMLResponse:
    web = state(request)
    filters = _filters(request.query_params)
    page = max(page, 0)
    rows, more = await web.finance.transactions(filters, page=page)
    return render(
        request,
        "finance/transactions.html",
        active="transactions",
        rows=rows,
        more=more,
        page=page,
        filters=filters,
        query=_query(filters),
        categories=await web.finance.categories(),
        tax_tags=web.settings.finance.tax_tags,
        any_tax=ANY_TAX,
        msg=MESSAGES.get(str(request.query_params.get("msg", ""))),
        type_labels=TYPE_LABELS,
    )


@router.get("/transactions/rows", response_class=HTMLResponse)
async def transaction_rows(request: Request, page: int = 0) -> HTMLResponse:
    web = state(request)
    filters = _filters(request.query_params)
    rows, more = await web.finance.transactions(filters, page=max(page, 0))
    return render(
        request,
        "finance/_rows.html",
        rows=rows,
        more=more,
        page=max(page, 0),
        query=_query(filters),
        type_labels=TYPE_LABELS,
    )


def _query(filters: Filters) -> str:
    from urllib.parse import urlencode

    params = {
        "q": filters.q,
        "from": filters.date_from or "",
        "to": filters.date_to or "",
        "type": filters.type or "",
        "category": filters.category_id if filters.category_id is not None else "",
        "has_file": "1" if filters.has_file else "",
        "tax": filters.tax or "",
    }
    return urlencode({k: v for k, v in params.items() if v != ""})


def _tax_choices(web: WebState, current: str | None) -> list[str]:
    """Configured tax marks, plus a mark of the transaction that is no longer configured."""
    tags = list(web.settings.finance.tax_tags)
    if current and current not in tags:
        tags.append(current)
    return tags


async def _form_context(web: WebState, tx: Any, values: dict[str, Any]) -> dict[str, Any]:
    return {
        "active": "transactions",
        "tx": tx,
        "values": values,
        "tax_tags": _tax_choices(web, tx.tax_tag if tx else None),
        "categories": await web.finance.categories(include_archived=False),
        "attachments": await web.finance.attachments(tx.id) if tx else [],
        "currency": web.finance.currency,
    }


def _values_from_tx(tx: Any) -> dict[str, Any]:
    return {
        "type": tx.type,
        "amount": f"{tx.amount_cents // 100},{tx.amount_cents % 100:02d}",
        "currency": tx.currency,
        "transaction_date": tx.transaction_date,
        "merchant_or_party": tx.merchant_or_party or "",
        "short_title": tx.short_title,
        "category_id": tx.category_id,
        "notes": tx.notes or "",
        "ai_notes": tx.ai_notes or "",
        "tax_tag": tx.tax_tag or "",
    }


async def _parse_tx_form(
    web: WebState, form: FormData, current_tax: str | None = None
) -> tuple[dict[str, Any], dict[str, Any], dict[str, str]]:
    """Returns ``(db values, raw form values for redisplay, errors)``."""
    raw = {
        key: str(form.get(key, "") or "").strip()
        for key in (
            "type",
            "amount",
            "currency",
            "transaction_date",
            "merchant_or_party",
            "short_title",
            "category_id",
            "notes",
            "ai_notes",
            "tax_tag",
        )
    }
    errors: dict[str, str] = {}
    values: dict[str, Any] = {}
    tx_type = raw["type"] if raw["type"] in ("expense", "income") else None
    if tx_type is None:
        errors["type"] = "Bitte Ausgabe oder Einnahme wählen."
    values["type"] = tx_type
    try:
        cents, symbol_currency = parse_amount(raw["amount"])
        values["amount_cents"] = cents
    except AmountError as exc:
        errors["amount"] = f"Betrag ungültig ({exc})."
        symbol_currency = None
    currency = (raw["currency"] or symbol_currency or web.finance.currency).upper()
    if not re.fullmatch(r"[A-Z]{3}", currency):
        errors["currency"] = "Währung als ISO-Code, z. B. EUR."
    values["currency"] = currency
    tx_date = _date(raw["transaction_date"])
    if tx_date is None:
        errors["transaction_date"] = "Bitte ein gültiges Datum."
    values["transaction_date"] = tx_date
    values["merchant_or_party"] = raw["merchant_or_party"][:120] or None
    title = raw["short_title"] or raw["merchant_or_party"]
    if not title:
        errors["short_title"] = "Bitte einen Titel angeben."
    values["short_title"] = title[:80]
    category_id = _int(raw["category_id"]) if raw["category_id"] else None
    if category_id is not None:
        category = await web.finance_repo.category(category_id)
        if category is None:
            errors["category_id"] = "Kategorie gibt es nicht."
        elif tx_type and not category.fits(tx_type):
            errors["category_id"] = "Kategorie passt nicht zum Typ."
    values["category_id"] = category_id
    values["notes"] = raw["notes"][:2000] or None
    values["ai_notes"] = raw["ai_notes"][:2000] or None
    tax_tag = raw["tax_tag"] or None
    if tax_tag is not None and tax_tag not in _tax_choices(web, current_tax):
        errors["tax_tag"] = "Steuer-Markierung gibt es nicht."
    values["tax_tag"] = tax_tag
    return values, raw, errors


async def _store_upload(web: WebState, tx_id: int, tx_date: str, upload: Any) -> str | None:
    """Save an optional uploaded receipt into the archive; returns an error text."""
    if not isinstance(upload, UploadFile) or not upload.filename:
        return None
    data = await upload.read(MAX_UPLOAD_BYTES + 1)
    if not data:
        return None
    if len(data) > MAX_UPLOAD_BYTES:
        return "Datei ist größer als 20 MB."
    mime = sniff_mime(data)
    if mime is None:
        return "Nur JPEG, PNG, WebP, HEIC oder PDF."
    day = date.fromisoformat(tx_date)
    path = await web.files.save_archive(f"t{tx_id}", data, mime, day.year, day.month)
    name = (upload.filename or "")[-120:] or None
    await web.finance.add_attachment(tx_id, path, mime, len(data), sha256_hex(data), name)
    log.info("Web: Datei zu Transaktion %d hochgeladen", tx_id)
    return None


@router.get("/transactions/new", response_class=HTMLResponse)
async def new_transaction(request: Request) -> HTMLResponse:
    web = state(request)
    values = {
        "type": "expense",
        "amount": "",
        "currency": web.finance.currency,
        "transaction_date": _local_today(web).isoformat(),
        "merchant_or_party": "",
        "short_title": "",
        "category_id": None,
        "notes": "",
        "ai_notes": "",
        "tax_tag": "",
    }
    return render(
        request,
        "finance/transaction_form.html",
        errors={},
        **await _form_context(web, None, values),
    )


@router.post("/transactions/new", response_model=None)
async def create_transaction(request: Request, form: CsrfForm) -> Response:
    web = state(request)
    values, raw, errors = await _parse_tx_form(web, form)
    if errors:
        return render(
            request,
            "finance/transaction_form.html",
            status_code=400,
            errors=errors,
            **await _form_context(web, None, {**raw, "category_id": _int(raw["category_id"])}),
        )
    tx_id = await web.finance.save_transaction(None, values)
    log.info("Web: Transaktion %d manuell angelegt", tx_id)
    upload_error = await _store_upload(web, tx_id, values["transaction_date"], form.get("file"))
    suffix = "?msg=created" if upload_error is None else "?upload_error=1"
    return RedirectResponse(f"/transactions/{tx_id}{suffix}", status_code=303)


@router.get("/transactions/{tx_id}", response_class=HTMLResponse)
async def edit_transaction(request: Request, tx_id: int) -> HTMLResponse:
    web = state(request)
    tx = await web.finance.transaction(tx_id)
    if tx is None:
        return render(request, "error.html", status_code=404, message="Buchung nicht gefunden.")
    errors = {}
    if request.query_params.get("upload_error"):
        errors["file"] = "Die Datei wurde nicht übernommen (Typ oder Größe)."
    return render(
        request,
        "finance/transaction_form.html",
        errors=errors,
        msg=MESSAGES.get(str(request.query_params.get("msg", ""))),
        **await _form_context(web, tx, _values_from_tx(tx)),
    )


@router.post("/transactions/{tx_id}", response_model=None)
async def update_transaction(request: Request, tx_id: int, form: CsrfForm) -> Response:
    web = state(request)
    tx = await web.finance.transaction(tx_id)
    if tx is None:
        return render(request, "error.html", status_code=404, message="Buchung nicht gefunden.")
    values, raw, errors = await _parse_tx_form(web, form, tx.tax_tag)
    if errors:
        return render(
            request,
            "finance/transaction_form.html",
            status_code=400,
            errors=errors,
            **await _form_context(web, tx, {**raw, "category_id": _int(raw["category_id"])}),
        )
    await web.finance.save_transaction(tx_id, values)
    upload_error = await _store_upload(web, tx_id, values["transaction_date"], form.get("file"))
    suffix = "?msg=saved" if upload_error is None else "?upload_error=1"
    return RedirectResponse(f"/transactions/{tx_id}{suffix}", status_code=303)


@router.get("/transactions/{tx_id}/delete", response_class=HTMLResponse)
async def confirm_delete(request: Request, tx_id: int) -> HTMLResponse:
    web = state(request)
    tx = await web.finance.transaction(tx_id)
    if tx is None:
        return render(request, "error.html", status_code=404, message="Buchung nicht gefunden.")
    return render(
        request, "finance/delete.html", active="transactions", tx=tx, type_labels=TYPE_LABELS
    )


@router.post("/transactions/{tx_id}/delete")
async def delete_transaction(request: Request, tx_id: int, _: CsrfForm) -> RedirectResponse:
    web = state(request)
    removed = await web.finance.delete_transaction(tx_id)
    log.info("Web: Transaktion %d gelöscht (%d Datei(en))", tx_id, removed)
    return RedirectResponse("/transactions?msg=deleted", status_code=303)


@router.get("/files/{attachment_id}", response_model=None)
async def attachment_file(request: Request, attachment_id: int, download: int = 0) -> Response:
    web = state(request)
    row = await web.finance.attachment(attachment_id)
    if row is None:
        return render(request, "error.html", status_code=404, message="Datei nicht gefunden.")
    try:
        path = web.files.resolve(row["file_path"])
    except UnsafePathError:
        return render(request, "error.html", status_code=404, message="Datei nicht gefunden.")
    if not path.is_file():
        return render(request, "error.html", status_code=404, message="Datei fehlt auf der Platte.")
    inline = not download and row["mime"] in INLINE_MIMES
    name = row["original_name"] or path.name
    return FileResponse(
        path,
        media_type=row["mime"],
        filename=name,
        content_disposition_type="inline" if inline else "attachment",
        headers={"Content-Security-Policy": "sandbox", "Cache-Control": "private, no-store"},
    )


# --- categories --------------------------------------------------------------------------------


def _category_values(form: FormData) -> tuple[dict[str, Any], str | None]:
    try:
        name = clean_category_name(str(form.get("name", "")))
    except CategoryNameError as exc:
        return {}, str(exc)
    applies = str(form.get("applies_to", "expense"))
    if applies not in APPLIES_LABELS:
        return {}, "Ungültiger Typ."
    color = str(form.get("color", "") or "").strip()
    if color and not COLOR_RE.match(color):
        return {}, "Farbe als #RRGGBB."
    icon = str(form.get("icon", "") or "").strip()
    if len(icon) > 8 or any(ch.isascii() and ch.isalnum() for ch in icon):
        return {}, "Icon: ein Emoji."
    return {
        "name": name,
        "applies_to": applies,
        "color": color or None,
        "icon": icon or None,
        "keep_file": int(form.get("keep_file") == "1"),
    }, None


async def _categories_page(
    request: Request, error: str | None = None, status_code: int = 200
) -> HTMLResponse:
    web = state(request)
    rows: list[CategoryRow] = await web.finance.categories()
    return render(
        request,
        "finance/categories.html",
        status_code=status_code,
        active="categories",
        categories=rows,
        applies_labels=APPLIES_LABELS,
        error=error,
        msg=MESSAGES.get(str(request.query_params.get("msg", ""))),
    )


@router.get("/categories", response_class=HTMLResponse)
async def categories(request: Request) -> HTMLResponse:
    return await _categories_page(request)


@router.post("/categories", response_model=None)
async def create_category(request: Request, form: CsrfForm) -> Response:
    web = state(request)
    values, error = _category_values(form)
    if error is None and await web.finance_repo.category_by_name(values["name"]):
        error = "Eine Kategorie mit diesem Namen gibt es schon."
    if error:
        return await _categories_page(request, error, 400)
    category, _ = await web.finance_repo.create_category(
        values["name"], values["applies_to"], keep_file=bool(values["keep_file"])
    )
    await web.finance.update_category(category.id, values)
    return RedirectResponse("/categories?msg=created", status_code=303)


@router.post("/categories/{category_id}", response_model=None)
async def update_category(request: Request, category_id: int, form: CsrfForm) -> Response:
    web = state(request)
    if await web.finance_repo.category(category_id) is None:
        return await _categories_page(request, "Kategorie nicht gefunden.", 404)
    action = form.get("action", "save")
    if action in ("archive", "restore"):
        await web.finance.update_category(category_id, {"archived": int(action == "archive")})
        return RedirectResponse(
            f"/categories?msg={'archived' if action == 'archive' else 'restored'}",
            status_code=303,
        )
    if action == "delete":
        if not await web.finance.delete_category(category_id):
            return RedirectResponse("/categories?msg=in_use", status_code=303)
        return RedirectResponse("/categories?msg=deleted", status_code=303)
    values, error = _category_values(form)
    existing = await web.finance_repo.category_by_name(values.get("name", "")) if values else None
    if error is None and existing is not None and existing.id != category_id:
        error = "Eine Kategorie mit diesem Namen gibt es schon."
    if error:
        return await _categories_page(request, error, 400)
    await web.finance.update_category(category_id, values)
    return RedirectResponse("/categories?msg=saved", status_code=303)


# --- status ------------------------------------------------------------------------------------


@router.get("/status", response_class=HTMLResponse)
async def status(request: Request) -> HTMLResponse:
    web = state(request)
    data = web.finance
    usage = UsageRecorder(web.database, web.clock, web.settings.ai.prices)
    summary = await usage.summary(web.settings.storage.tz)
    pending_deletions = await web.database.fetch_value("SELECT COUNT(*) FROM scheduled_deletions")
    calendar = None
    if "calendar" in web.settings.modules.enabled:
        from stashbot.modules.calendar.cli import status_text

        calendar = {"counts": await data.calendar_counts(), "google": status_text(web.settings)}
    now = web.clock.now()
    tz = web.settings.storage.tz
    backups = [
        {
            "target": s.target,
            "ok": s.problem is None,
            "text": describe(s, now),
            "at": s.at.astimezone(tz).strftime("%d.%m.%Y %H:%M") if s.at else "–",
        }
        for s in evaluate(web.settings, now)
    ]
    return render(
        request,
        "finance/status.html",
        active="status",
        queue=await data.queue_counts(),
        jobs=await data.job_runs(),
        open_batches=await data.open_batches(),
        batches=await data.recent_batches(),
        usage={
            "Heute": combine(summary.today),
            "Monat": combine(summary.month),
            "Gesamt": combine(summary.total),
        },
        by_module=by_module(summary.total),
        by_purpose=[(usage_label(k), t) for k, t in sorted(summary.total.items())],
        calendar=calendar,
        backups=backups,
        backup_monitor=web.settings.backup.monitor,
        model=web.settings.ai.model,
        price_known=(web.settings.ai.model or "") in web.settings.ai.prices,
        pending_deletions=pending_deletions,
    )


# --- export ------------------------------------------------------------------------------------


def _csv_text(value: str | None) -> str:
    text = (value or "").replace("\r\n", " ").replace("\n", " ")
    return "'" + text if text.startswith(CSV_INJECTION) else text


def _csv_amount(cents: int, tx_type: str) -> str:
    sign = "-" if tx_type == "expense" else ""
    return f"{sign}{cents // 100},{cents % 100:02d}"


@router.get("/export.csv")
async def export_csv(request: Request) -> Response:
    web = state(request)
    filters = _filters(request.query_params)
    rows = await web.finance.all_transactions(filters)
    out = io.StringIO()
    writer = csv.writer(out, delimiter=";", lineterminator="\r\n")
    writer.writerow(
        [
            "ID",
            "Datum",
            "Typ",
            "Betrag",
            "Währung",
            "Kategorie",
            "Händler/Partei",
            "Titel",
            "Notizen",
            "KI-Notizen",
            "Quelle",
            "Belege",
        ]
    )
    for tx in rows:
        writer.writerow(
            [
                tx.id,
                date.fromisoformat(tx.transaction_date).strftime("%d.%m.%Y"),
                "Einnahme" if tx.type == "income" else "Ausgabe",
                _csv_amount(tx.amount_cents, tx.type),
                tx.currency,
                _csv_text(tx.category_label),
                _csv_text(tx.merchant_or_party),
                _csv_text(tx.short_title),
                _csv_text(tx.notes),
                _csv_text(tx.ai_notes),
                tx.source,
                tx.files,
            ]
        )
    span = f"{filters.date_from or 'anfang'}_{filters.date_to or 'heute'}"
    return Response(
        "﻿" + out.getvalue(),
        media_type="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="stashbot-{span}.csv"',
            "Cache-Control": "no-store",
        },
    )


# --- tax export ------------------------------------------------------------------------------

MIN_YEAR, MAX_YEAR = 2000, 2100


@router.get("/tax", response_class=HTMLResponse)
async def tax_page(request: Request) -> HTMLResponse:
    web = state(request)
    years = await web.finance.tax_years()
    today = _local_today(web)
    year = _int(request.query_params.get("year")) or (years[0] if years else today.year)
    if not MIN_YEAR <= year <= MAX_YEAR:
        year = today.year
    choices = sorted(set(years) | {today.year, year}, reverse=True)
    summary = await web.finance.tax_summary(year)
    return render(
        request,
        "finance/tax.html",
        active="tax",
        year=year,
        years=choices,
        summary=summary,
        total_count=sum(s.count for s in summary),
        total_expense=sum(s.expense for s in summary),
        total_income=sum(s.income for s in summary),
        without_file=sum(s.without_file for s in summary),
        foreign=sum(s.foreign for s in summary),
        currency=web.finance.currency,
        any_tax=ANY_TAX,
        tax_tags=web.settings.finance.tax_tags,
    )


def _write_tax_zip(
    tmp_dir: Path, year: int, rows: list[Any], files: dict[int, list[ExportFile]]
) -> tuple[Path, ExportResult]:
    """Write the ZIP to a private temporary file (removed after sending, or on failure)."""
    tmp_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    handle, name = tempfile.mkstemp(prefix="tax-export-", suffix=".zip", dir=tmp_dir)
    os.close(handle)
    target = Path(name)
    try:
        return target, build_tax_zip(target, year, rows, lambda tx_id: files.get(tx_id, []))
    except BaseException:
        target.unlink(missing_ok=True)
        raise


@router.get("/tax/{year}.zip", response_model=None)
async def tax_zip(request: Request, year: int) -> Response:
    web = state(request)
    if not MIN_YEAR <= year <= MAX_YEAR:
        return render(request, "error.html", status_code=404, message="Ungültiges Jahr.")
    rows = await web.finance.tax_transactions(year)
    files: dict[int, list[ExportFile]] = {}
    for tx in rows:
        for attachment in await web.finance.attachments(tx.id):
            try:
                path = web.files.resolve(attachment["file_path"])
            except UnsafePathError:
                continue
            files.setdefault(tx.id, []).append(ExportFile(path, attachment["mime"]))
    target, result = await asyncio.to_thread(
        _write_tax_zip, web.settings.storage.tmp_dir, year, rows, files
    )
    log.info(
        "Web: Steuer-Export %d (%d Buchungen, %d Dateien, %d fehlen)",
        year,
        result.transactions,
        result.files,
        result.missing,
    )
    return FileResponse(
        target,
        media_type="application/zip",
        filename=f"stashbot-steuer-{year}.zip",
        headers={"Cache-Control": "private, no-store"},
        background=BackgroundTask(target.unlink, missing_ok=True),
    )
