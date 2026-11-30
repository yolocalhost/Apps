"""Web authentication, CSRF, and route behaviour."""

from __future__ import annotations

import re

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from aimemory.config import Settings
from aimemory.main import create_app

from .conftest import PASSWORD, TOKEN, login, make_settings


def csrf_from(html: str) -> str:
    match = re.search(r'name="csrf_token" value="([^"]+)"', html)
    assert match, "csrf token missing from page"
    return match.group(1)


def test_healthz_is_public(client: TestClient) -> None:
    response = client.get("/healthz")
    assert response.status_code == 200
    assert response.json()["status"] == "ok"


def test_unauthenticated_page_redirects_to_login(client: TestClient) -> None:
    response = client.get("/?q=docker", follow_redirects=False)
    assert response.status_code == 303
    assert response.headers["location"].startswith("/login?next=")


def test_login_rejects_wrong_password(client: TestClient) -> None:
    response = login(client, password="nope")
    assert response.status_code == 401
    assert "not correct" in response.text


def test_login_accepts_config_secret_and_sets_cookie(client: TestClient) -> None:
    response = login(client)
    assert response.status_code == 303
    cookie_header = response.headers.get("set-cookie", "")
    assert "aimemory_session=" in cookie_header
    assert "HttpOnly" in cookie_header
    assert "SameSite=strict" in cookie_header


def test_login_accepts_mcp_token(client: TestClient) -> None:
    response = login(client, password=TOKEN)
    assert response.status_code == 303


def test_next_parameter_cannot_leave_the_site(client: TestClient) -> None:
    response = login(client, next_path="https://evil.example/steal")
    assert response.headers["location"] == "/"


def test_login_requires_csrf(client: TestClient) -> None:
    client.get("/login")
    response = client.post(
        "/login", data={"password": PASSWORD, "next": "/"}, follow_redirects=False
    )
    assert response.status_code == 400
    assert "aimemory_session=" not in response.headers.get("set-cookie", "")


def test_login_rejects_forged_csrf(client: TestClient) -> None:
    client.get("/login")
    response = client.post(
        "/login",
        data={"password": PASSWORD, "next": "/", "csrf_token": "not-the-real-token"},
        follow_redirects=False,
    )
    assert response.status_code == 400


def test_login_page_embeds_csrf_token(client: TestClient) -> None:
    page = client.get("/login")
    assert csrf_from(page.text)


def test_login_is_throttled(client: TestClient) -> None:
    statuses = [login(client, password="wrong").status_code for _ in range(11)]
    assert statuses[-1] == 429


def test_logout_requires_csrf(client: TestClient) -> None:
    login(client)
    response = client.post("/logout", data={}, follow_redirects=False)
    assert response.status_code == 400


def test_logout_clears_session(signed_in: TestClient) -> None:
    page = signed_in.get("/")
    token = csrf_from(page.text)
    response = signed_in.post("/logout", data={"csrf_token": token}, follow_redirects=False)
    assert response.status_code == 303
    assert signed_in.get("/", follow_redirects=False).status_code == 303


def test_ui_auth_can_be_disabled_on_loopback(tmp_path) -> None:  # noqa: ANN001
    settings = make_settings(tmp_path, ui_auth=False)
    with TestClient(create_app(settings)) as client:
        response = client.get("/")
    assert response.status_code == 200


def test_ui_auth_off_rejects_public_bind(tmp_path) -> None:  # noqa: ANN001
    with pytest.raises(ValueError, match="loopback"):
        Settings(
            db_path=tmp_path / "m.db",
            token=TOKEN,
            ui_auth=False,
            bind_host="0.0.0.0",
        )


def test_missing_token_fails_fast(tmp_path) -> None:  # noqa: ANN001
    with pytest.raises(ValidationError):
        Settings(db_path=tmp_path / "m.db", token="short")  # type: ignore[call-arg]


def test_session_secret_persists_between_runs(tmp_path) -> None:  # noqa: ANN001
    settings = make_settings(tmp_path)
    first = settings.resolve_session_secret()
    second = make_settings(tmp_path).resolve_session_secret()
    assert first == second
    assert (tmp_path / ".session_secret").stat().st_mode & 0o777 == 0o600
