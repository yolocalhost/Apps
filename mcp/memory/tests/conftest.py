"""Shared fixtures."""

from __future__ import annotations

import re
from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from aimemory.config import Settings
from aimemory.db import Database
from aimemory.main import create_app
from aimemory.service import MemoryService

TOKEN = "test-token-0123456789abcdef"
PASSWORD = "ui-password"


def make_settings(tmp_path: Path, **overrides: object) -> Settings:
    values: dict[str, object] = {
        "db_path": tmp_path / "memory.db",
        "token": TOKEN,
        "ui_password": PASSWORD,
        "port": 8765,
        "bind_host": "127.0.0.1",
    }
    values.update(overrides)
    return Settings(**values)  # type: ignore[arg-type]


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return make_settings(tmp_path)


@pytest.fixture
def service(settings: Settings) -> Iterator[MemoryService]:
    database = Database(settings.db_path)
    database.migrate()
    yield MemoryService(database)


@pytest.fixture
def client(settings: Settings) -> Iterator[TestClient]:
    app = create_app(settings)
    with TestClient(app) as test_client:
        yield test_client


def csrf_from(html: str) -> str:
    match = re.search(r'name="csrf_token" value="([^"]+)"', html)
    assert match, "csrf token missing from page"
    return match.group(1)


def login(client: TestClient, password: str = PASSWORD, next_path: str = "/"):
    """Sign in through the real form, including its CSRF token."""
    page = client.get("/login")
    token = csrf_from(page.text)
    return client.post(
        "/login",
        data={"password": password, "next": next_path, "csrf_token": token},
        follow_redirects=False,
    )


@pytest.fixture
def signed_in(client: TestClient) -> TestClient:
    response = login(client)
    assert response.status_code == 303, response.text
    return client
