"""LLM client interface for receipt analysis + the Gemini implementation (``google-genai``).

The rest of the finance module only sees :class:`LLMClient` and these plain dataclasses, so
tests run against a fake and a different provider could be added later. Only the finance
module may import this (AGENTS.md rule 2: never the vault).
"""

from __future__ import annotations

import asyncio
import io
import logging
import random
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol

log = logging.getLogger(__name__)

BatchState = Literal["pending", "running", "succeeded", "failed", "cancelled", "expired"]


@dataclass(frozen=True)
class TextPart:
    text: str


@dataclass(frozen=True)
class FilePart:
    """A file previously uploaded via :meth:`LLMClient.upload_file`."""

    uri: str
    mime: str


@dataclass(frozen=True)
class InlinePart:
    data: bytes
    mime: str


Part = TextPart | FilePart | InlinePart


@dataclass(frozen=True)
class LLMRequest:
    system_instruction: str
    parts: Sequence[Part]
    json_schema: dict[str, Any]
    key: str = ""  # echoed back in batch results


@dataclass(frozen=True)
class Usage:
    input_tokens: int = 0
    output_tokens: int = 0
    thinking_tokens: int = 0


@dataclass(frozen=True)
class LLMResponse:
    text: str | None
    usage: Usage = field(default_factory=Usage)
    error: str | None = None  # blocked / empty answer


@dataclass(frozen=True)
class BatchResult:
    key: str | None  # None if the provider did not echo it (then: input order)
    text: str | None
    error: str | None
    usage: Usage = field(default_factory=Usage)


@dataclass(frozen=True)
class BatchInfo:
    name: str
    display_name: str | None
    state: BatchState
    error: str | None = None
    results: Sequence[BatchResult] | None = None


@dataclass(frozen=True)
class UploadedFile:
    name: str
    uri: str
    mime: str


class LLMClient(Protocol):
    async def upload_file(self, data: bytes, mime: str, display_name: str) -> UploadedFile: ...

    async def delete_file(self, name: str) -> None: ...

    async def create_batch(
        self, model: str, requests: Sequence[LLMRequest], display_name: str
    ) -> BatchInfo: ...

    async def get_batch(self, name: str) -> BatchInfo: ...

    async def cancel_batch(self, name: str) -> None: ...

    async def list_batches(self) -> list[BatchInfo]: ...

    async def generate(self, model: str, request: LLMRequest) -> LLMResponse: ...


class LLMUnavailableError(RuntimeError):
    """No API key / model configured."""


# --- retries -------------------------------------------------------------------------------------


def is_transient(exc: BaseException) -> bool:
    code = getattr(exc, "code", None)
    if isinstance(code, int):
        return code == 429 or code >= 500
    import httpx

    return isinstance(exc, httpx.TransportError | asyncio.TimeoutError)


async def with_retries[T](
    call: Callable[[], Awaitable[T]],
    *,
    attempts: int = 5,
    base_delay: float = 1.0,
    max_delay: float = 60.0,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> T:
    """Exponential backoff with jitter for 429/5xx/network errors; others raise at once."""
    for attempt in range(1, attempts + 1):
        try:
            return await call()
        except Exception as exc:
            if attempt == attempts or not is_transient(exc):
                raise
            delay = min(max_delay, base_delay * 2 ** (attempt - 1)) * (0.5 + random.random() / 2)
            log.warning(
                "Gemini: vorübergehender Fehler (%s), neuer Versuch in %.1f s",
                type(exc).__name__,
                delay,
            )
            await sleep(delay)
    raise AssertionError("unreachable")  # pragma: no cover


# --- Gemini --------------------------------------------------------------------------------------

_STATE_MAP: dict[str, BatchState] = {
    "JOB_STATE_UNSPECIFIED": "pending",
    "JOB_STATE_QUEUED": "pending",
    "JOB_STATE_PENDING": "pending",
    "JOB_STATE_RUNNING": "running",
    "JOB_STATE_UPDATING": "running",
    "JOB_STATE_PAUSED": "running",
    "JOB_STATE_CANCELLING": "running",
    "JOB_STATE_SUCCEEDED": "succeeded",
    "JOB_STATE_PARTIALLY_SUCCEEDED": "succeeded",
    "JOB_STATE_FAILED": "failed",
    "JOB_STATE_CANCELLED": "cancelled",
    "JOB_STATE_EXPIRED": "expired",
}


def map_state(state: Any) -> BatchState:
    key = getattr(state, "value", state) or "JOB_STATE_UNSPECIFIED"
    return _STATE_MAP.get(str(key), "pending")


def usage_from(metadata: Any) -> Usage:
    if metadata is None:
        return Usage()
    return Usage(
        input_tokens=int(getattr(metadata, "prompt_token_count", None) or 0),
        output_tokens=int(getattr(metadata, "candidates_token_count", None) or 0),
        thinking_tokens=int(getattr(metadata, "thoughts_token_count", None) or 0),
    )


def response_text(response: Any) -> tuple[str | None, str | None]:
    """``(text, error)`` of a GenerateContentResponse; blocked/empty answers become errors."""
    if response is None:
        return None, "leere Antwort"
    try:
        text = response.text
    except (ValueError, AttributeError):
        text = None
    if text:
        return text, None
    feedback = getattr(response, "prompt_feedback", None)
    reason = getattr(feedback, "block_reason", None) if feedback else None
    candidates = getattr(response, "candidates", None) or []
    finish = getattr(candidates[0], "finish_reason", None) if candidates else None
    return None, f"keine Antwort (block={reason}, finish={finish})"


def results_from_batch(job: Any) -> list[BatchResult] | None:
    dest = getattr(job, "dest", None)
    responses = getattr(dest, "inlined_responses", None) if dest else None
    if responses is None:
        return None
    results: list[BatchResult] = []
    for item in responses:
        key = (item.metadata or {}).get("key") if getattr(item, "metadata", None) else None
        if item.error is not None:
            message = f"{item.error.code}: {item.error.message}"
            results.append(BatchResult(key, None, message))
            continue
        text, error = response_text(item.response)
        usage = usage_from(getattr(item.response, "usage_metadata", None))
        results.append(BatchResult(key, text, error, usage))
    return results


class GeminiClient:
    def __init__(
        self, api_key: str, *, timeout_seconds: float = 120, thinking_level: str | None = None
    ) -> None:
        from google import genai
        from google.genai import types

        self._types = types
        self._client = genai.Client(
            api_key=api_key, http_options=types.HttpOptions(timeout=int(timeout_seconds * 1000))
        )
        self._thinking_level = thinking_level

    def _contents(self, request: LLMRequest) -> list[Any]:
        types = self._types
        parts: list[Any] = []
        for part in request.parts:
            if isinstance(part, TextPart):
                parts.append(types.Part.from_text(text=part.text))
            elif isinstance(part, FilePart):
                parts.append(types.Part.from_uri(file_uri=part.uri, mime_type=part.mime))
            else:
                parts.append(types.Part.from_bytes(data=part.data, mime_type=part.mime))
        return [types.Content(role="user", parts=parts)]

    def _config(self, request: LLMRequest) -> Any:
        types = self._types
        thinking = (
            types.ThinkingConfig(thinking_level=types.ThinkingLevel(self._thinking_level.upper()))
            if self._thinking_level
            else None
        )
        return types.GenerateContentConfig(
            system_instruction=request.system_instruction,
            temperature=0,
            response_mime_type="application/json",
            response_json_schema=request.json_schema,
            thinking_config=thinking,
        )

    def _info(self, job: Any, *, with_results: bool = False) -> BatchInfo:
        error = getattr(job, "error", None)
        return BatchInfo(
            name=job.name,
            display_name=getattr(job, "display_name", None),
            state=map_state(job.state),
            error=f"{error.code}: {error.message}" if error else None,
            results=results_from_batch(job) if with_results else None,
        )

    async def upload_file(self, data: bytes, mime: str, display_name: str) -> UploadedFile:
        config = self._types.UploadFileConfig(mime_type=mime, display_name=display_name)
        uploaded = await with_retries(
            lambda: self._client.aio.files.upload(file=io.BytesIO(data), config=config)
        )
        return UploadedFile(
            name=uploaded.name or "", uri=uploaded.uri or "", mime=uploaded.mime_type or mime
        )

    async def delete_file(self, name: str) -> None:
        await with_retries(lambda: self._client.aio.files.delete(name=name))

    async def create_batch(
        self, model: str, requests: Sequence[LLMRequest], display_name: str
    ) -> BatchInfo:
        types = self._types
        inlined = [
            types.InlinedRequest(
                contents=self._contents(r), config=self._config(r), metadata={"key": r.key}
            )
            for r in requests
        ]
        # No retry: batch creation is not idempotent (a retry could create a second job).
        job = await self._client.aio.batches.create(
            model=model, src=inlined, config=types.CreateBatchJobConfig(display_name=display_name)
        )
        return self._info(job)

    async def get_batch(self, name: str) -> BatchInfo:
        job = await with_retries(lambda: self._client.aio.batches.get(name=name))
        return self._info(job, with_results=map_state(job.state) == "succeeded")

    async def cancel_batch(self, name: str) -> None:
        await with_retries(lambda: self._client.aio.batches.cancel(name=name))

    async def list_batches(self) -> list[BatchInfo]:
        pager = await with_retries(
            lambda: self._client.aio.batches.list(
                config=self._types.ListBatchJobsConfig(page_size=50)
            )
        )
        return [self._info(job) async for job in pager]

    async def generate(self, model: str, request: LLMRequest) -> LLMResponse:
        response = await with_retries(
            lambda: self._client.aio.models.generate_content(
                model=model, contents=self._contents(request), config=self._config(request)
            )
        )
        text, error = response_text(response)
        return LLMResponse(text, usage_from(response.usage_metadata), error)
