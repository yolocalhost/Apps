"""Opt-in checks against the real model behind MEMORY_LLM_URL.

Skipped unless MEMORY_LLM_LIVE=1 and MEMORY_LLM_URL, MEMORY_LLM_API_KEY, and
MEMORY_LLM_MODELS are set. Run after changing a prompt:

    MEMORY_LLM_LIVE=1 uv run pytest -q tests/test_llm_live.py
"""

from __future__ import annotations

import os

import pytest

from aimemory.config import Settings
from aimemory.llm import find_same
from aimemory.models import WriteRequest
from aimemory.service import MemoryService

pytestmark = pytest.mark.skipif(
    os.environ.get("MEMORY_LLM_LIVE") != "1"
    or not all(
        os.environ.get(name)
        for name in ("MEMORY_LLM_URL", "MEMORY_LLM_API_KEY", "MEMORY_LLM_MODELS")
    ),
    reason="set MEMORY_LLM_LIVE=1 and the MEMORY_LLM_* variables to call the real model",
)

# (existing memory, new memory, expected verdict): "same", "conflict", or "unrelated".
CASES = [
    (
        "The API server listens on port 8000.",
        "The API server port is 8000.",
        "same",
    ),
    (
        "The API server listens on port 8000.",
        "The API server now listens on port 9000 since the March release.",
        "conflict",
    ),
    (
        "Run tests with `uv run pytest -q`.",
        "Use `uv run pytest -q` to run the test suite.",
        "same",
    ),
    (
        "Run tests with `uv run pytest -q`.",
        "Frontend components use CSS variables for colors.",
        "unrelated",
    ),
    (
        "Nightly backups are kept for 7 days.",
        "Nightly backups are now kept for 30 days.",
        "conflict",
    ),
    (
        "The staging database is PostgreSQL 15.",
        "The production database is PostgreSQL 16.",
        "unrelated",
    ),
]


@pytest.mark.parametrize(("existing", "new", "expected"), CASES)
def test_model_verdict(
    settings: Settings, service: MemoryService, existing: str, new: str, expected: str
) -> None:
    assert settings.llm_enabled
    candidate = service.get(service.write(WriteRequest(content=existing, source="ui")).id)
    check = find_same(settings, "", new, [candidate])
    verdict = (
        "same"
        if candidate.id in check.same
        else "conflict"
        if candidate.id in check.conflicts
        else "unrelated"
    )
    assert verdict == expected
    if verdict == "conflict":
        assert check.reasons.get(candidate.id)
