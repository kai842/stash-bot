from __future__ import annotations

import io
from datetime import UTC, date, datetime
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from google.genai import types
from PIL import Image
from pydantic import ValidationError

from stashbot.ai.client import (
    FilePart,
    GeminiClient,
    InlinePart,
    LLMRequest,
    TextPart,
    Usage,
    map_state,
    response_text,
    results_from_batch,
    usage_from,
    with_retries,
)
from stashbot.ai.preprocess import PreprocessError, prepare
from stashbot.ai.usage import (
    UsageRecorder,
    by_module,
    combine,
    cost_micros,
    usage_label,
    usage_report,
)
from stashbot.clock import FrozenClock
from stashbot.config import ModelPrice
from stashbot.core.db import Database
from stashbot.modules.finance.analysis.schemas import EXTRACTION_JSON_SCHEMA, parse_extraction
from tests.fakes import extraction

# --- schema ------------------------------------------------------------------------------------


def test_parse_extraction() -> None:
    result = parse_extraction(extraction(currency="eur", merchant_or_party="  "))
    assert result.amount == "14.50" and result.currency == "EUR"
    assert result.merchant_or_party is None
    assert result.transaction_date == date(2026, 12, 8)
    fenced = parse_extraction("```json\n" + extraction(amount=None) + "\n```")
    assert fenced.amount is None


@pytest.mark.parametrize(
    "overrides",
    [
        {"amount": "14,50"},
        {"amount": "-3"},
        {"amount": 14.5},
        {"confidence": 1.5},
        {"currency": "EURO"},
        {"suggested_type": "transfer"},
        {"short_title": ""},
        {"unexpected": "x"},
        {"document_kind": "selfie"},
    ],
)
def test_parse_extraction_rejects(overrides: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        parse_extraction(extraction(**overrides))


def test_json_schema_matches_model() -> None:
    from stashbot.modules.finance.analysis.schemas import ExtractionResult

    assert set(EXTRACTION_JSON_SCHEMA["properties"]) <= set(ExtractionResult.model_fields)
    assert set(EXTRACTION_JSON_SCHEMA["required"]) <= set(EXTRACTION_JSON_SCHEMA["properties"])


# --- preprocessing -----------------------------------------------------------------------------


def _image(fmt: str, size: tuple[int, int]) -> bytes:
    out = io.BytesIO()
    Image.new("RGB", size, (10, 20, 30)).save(out, format=fmt)
    return out.getvalue()


def test_prepare_shrinks_and_converts() -> None:
    data, mime = prepare(_image("PNG", (4000, 1000)), "image/png")
    assert mime == "image/jpeg"
    with Image.open(io.BytesIO(data)) as image:
        assert max(image.size) == 2048


def test_prepare_passthrough_and_errors() -> None:
    assert prepare(b"heic-bytes", "image/heic") == (b"heic-bytes", "image/heic")
    assert prepare(b"%PDF-1.7 ...", "application/pdf")[1] == "application/pdf"
    for data, mime in (
        (b"garbage", "image/jpeg"),
        (b"nope", "application/pdf"),
        (b"x", "application/zip"),
    ):
        with pytest.raises(PreprocessError):
            prepare(data, mime)


# --- Gemini client helpers (real SDK types, no network) ---------------------------------------


def test_map_state() -> None:
    assert map_state(types.JobState.JOB_STATE_SUCCEEDED) == "succeeded"
    assert map_state("JOB_STATE_PARTIALLY_SUCCEEDED") == "succeeded"
    assert map_state(types.JobState.JOB_STATE_EXPIRED) == "expired"
    assert map_state(types.JobState.JOB_STATE_QUEUED) == "pending"
    assert map_state(None) == "pending"


def _response(text: str | None) -> types.GenerateContentResponse:
    parts = [types.Part(text=text)] if text is not None else []
    return types.GenerateContentResponse(
        candidates=[
            types.Candidate(
                content=types.Content(role="model", parts=parts),
                finish_reason=types.FinishReason.STOP,
            )
        ],
        usage_metadata=types.GenerateContentResponseUsageMetadata(
            prompt_token_count=1200, candidates_token_count=150, thoughts_token_count=30
        ),
    )


def test_results_from_batch() -> None:
    job = types.BatchJob(
        name="batches/1",
        state=types.JobState.JOB_STATE_SUCCEEDED,
        dest=types.BatchJobDestination(
            inlined_responses=[
                types.InlinedResponse(response=_response('{"a": 1}'), metadata={"key": "r1a1"}),
                types.InlinedResponse(
                    error=types.JobError(code=400, message="bad"), metadata={"key": "r2a1"}
                ),
                types.InlinedResponse(response=_response(None)),
            ]
        ),
    )
    results = results_from_batch(job)
    assert results is not None
    first, second, third = results
    assert (first.key, first.text, first.usage) == ("r1a1", '{"a": 1}', Usage(1200, 150, 30))
    assert second.error == "400: bad" and second.text is None
    assert third.key is None and third.text is None and third.error
    assert usage_from(None) == Usage()
    assert response_text(None) == (None, "leere Antwort")


def test_gemini_request_building_offline() -> None:
    client = GeminiClient("dummy-key", thinking_level="low")
    request = LLMRequest(
        "sys",
        [
            FilePart("https://f/1", "image/jpeg"),
            InlinePart(b"%PDF", "application/pdf"),
            TextPart("ctx"),
        ],
        {"type": "object"},
        key="r1a1",
    )
    (content,) = client._contents(request)
    assert content.parts is not None
    assert content.parts[0].file_data is not None
    assert content.parts[0].file_data.file_uri == "https://f/1"
    assert content.parts[1].inline_data is not None and content.parts[2].text == "ctx"
    config = client._config(request)
    assert config.response_mime_type == "application/json"
    assert config.response_json_schema == {"type": "object"} and config.temperature == 0
    assert config.thinking_config is not None


class _ApiError(Exception):
    def __init__(self, code: int) -> None:
        super().__init__(str(code))
        self.code = code


async def test_with_retries() -> None:
    sleeps: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    calls = {"n": 0}

    async def flaky() -> str:
        calls["n"] += 1
        if calls["n"] < 3:
            raise _ApiError(503)
        return "ok"

    assert await with_retries(flaky, sleep=fake_sleep) == "ok"
    assert len(sleeps) == 2 and sleeps[1] > sleeps[0] * 0.9

    async def bad_request() -> str:
        raise _ApiError(400)

    with pytest.raises(_ApiError):
        await with_retries(bad_request, sleep=fake_sleep)
    assert len(sleeps) == 2  # no retry for 4xx

    async def always_429() -> str:
        raise _ApiError(429)

    with pytest.raises(_ApiError):
        await with_retries(always_429, attempts=3, sleep=fake_sleep)


# --- usage -------------------------------------------------------------------------------------


def test_cost_micros() -> None:
    price = ModelPrice(input_per_mtok_usd=1.5, output_per_mtok_usd=7.5, batch_discount=0.5)
    usage = Usage(1_000_000, 100_000, 100_000)
    assert cost_micros(price, usage, batch=False) == 3_000_000  # $1.50 + 0.2M × $7.50
    assert cost_micros(price, usage, batch=True) == 1_500_000
    assert cost_micros(None, usage, batch=True) == 0


async def test_usage_summary(finance_db: Database, clock: FrozenClock) -> None:
    prices = {"m": ModelPrice(input_per_mtok_usd=1, output_per_mtok_usd=2)}
    recorder = UsageRecorder(finance_db, clock, prices, module="finance")
    clock.set(datetime(2026, 11, 30, 12, 0, tzinfo=UTC))
    await recorder.record("extract_batch", "m", Usage(1000, 100), batch=True)
    clock.set(datetime(2026, 12, 8, 12, 0, tzinfo=UTC))
    await recorder.record("extract_sync", "m", Usage(1000, 100), batch=False)
    clock.set(datetime(2026, 12, 9, 7, 0, tzinfo=UTC))
    await recorder.record("extract_batch", "m", Usage(2000, 0), batch=True)
    summary = await recorder.summary(ZoneInfo("Europe/Berlin"))
    assert combine(summary.today).calls == 1
    assert combine(summary.month).calls == 2
    assert combine(summary.total).calls == 3
    assert summary.total[("finance", "extract_batch")].input_tokens == 3000
    assert combine(summary.total).cost_usd_micros == 600 + 1200 + 1000
    calendar = UsageRecorder(finance_db, clock, prices, module="calendar")
    await calendar.record("correction", "m", Usage(1000, 0), batch=False)
    summary = await recorder.summary(ZoneInfo("Europe/Berlin"))
    modules = by_module(summary.total)
    assert list(modules) == ["calendar", "finance"]
    assert (modules["calendar"].calls, modules["finance"].calls) == (1, 3)
    assert usage_label(("calendar", "correction")) == "Termine · Korrekturen"
    text = usage_report(summary, model="m", priced=True)
    assert "<b>Termine</b>: $0.0010" in text and "  Korrekturen: 1 ×" in text
    assert "<b>Belege</b>" in text and "  sofort: 1 ×" in text


def test_voice_and_audio_pass_through_unchanged() -> None:
    ogg = b"OggS\x00\x02voice"
    assert prepare(ogg, "audio/ogg") == (ogg, "audio/ogg")
    assert prepare(b"ID3mp3", "audio/mpeg; x=1") == (b"ID3mp3", "audio/mpeg")
    with pytest.raises(PreprocessError, match="leer"):
        prepare(b"", "audio/ogg")
    with pytest.raises(PreprocessError):
        prepare(b"....ftypM4A", "audio/mp4")  # m4a: Gemini does not take it


def test_which_audio_the_ai_modules_accept() -> None:
    from stashbot.core.mime import analyzable, attachment_mime, is_audio

    assert analyzable("voice", None) and attachment_mime("voice", None) == "audio/ogg"
    assert analyzable("audio", "audio/mpeg") and is_audio("audio", "audio/mpeg")
    assert not analyzable("audio", "audio/mp4")
    assert not analyzable("video", "video/mp4")
    assert is_audio("document", "audio/ogg")  # shared from another messenger as a file
    assert not is_audio("document", None) and not is_audio("photo", None)
