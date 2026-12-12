"""Gemini rejects response schemas with bounds/formats ("too many states for serving").

Limits are enforced by the pydantic parsers instead; the schemas sent to Gemini stay plain.
"""

from typing import Any

import pytest

from stashbot.modules.calendar import correction as cal_correction
from stashbot.modules.calendar import prompt as cal_prompt
from stashbot.modules.finance.analysis import correction as fin_correction
from stashbot.modules.finance.analysis import service as fin_service

FORBIDDEN = {"minimum", "maximum", "maxItems", "minItems", "format", "maxLength", "pattern"}


def keys(node: Any) -> set[str]:
    found: set[str] = set()
    if isinstance(node, dict):
        for key, value in node.items():
            if key != "properties":
                found.add(key)
            found |= keys(value)
    elif isinstance(node, list):
        for value in node:
            found |= keys(value)
    return found


@pytest.mark.parametrize(
    "schema",
    [
        cal_prompt.EXTRACTION_JSON_SCHEMA,
        cal_correction.CORRECTION_JSON_SCHEMA,
        fin_correction.CORRECTION_JSON_SCHEMA,
    ],
    ids=["calendar-extraction", "calendar-correction", "finance-correction"],
)
def test_schema_has_no_complex_constraints(schema: dict[str, Any]) -> None:
    assert keys(schema) & FORBIDDEN == set()


def test_finance_extraction_schema_exists() -> None:
    # Finance extraction was verified live with its current bounds; keep it importable.
    assert fin_service.EXTRACTION_JSON_SCHEMA["type"] == "object"
