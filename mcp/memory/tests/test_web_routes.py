"""HTML pages and JSON API behaviour."""

from __future__ import annotations

import html as html_module
import re

import pytest
from fastapi.testclient import TestClient

from aimemory.models import UpdateRequest, WriteCheck, WriteRequest

from .conftest import login

XSS = "<script>alert('xss')</script>"


def csrf_from(html: str) -> str:
    match = re.search(r'name="csrf_token" value="([^"]+)"', html)
    assert match, "csrf token missing from page"
    return match.group(1)


@pytest.fixture
def page(signed_in: TestClient) -> tuple[TestClient, str]:
    response = signed_in.get("/")
    assert response.status_code == 200
    return signed_in, csrf_from(response.text)


def test_empty_state(client: TestClient) -> None:
    login(client)
    page = client.get("/")
    assert "Nothing saved yet" in page.text
    assert "Add the first memory" in page.text


def test_create_edit_delete_flow(page: tuple[TestClient, str]) -> None:
    client, token = page
    created = client.post(
        "/memories",
        data={
            "title": "Package manager",
            "content": "This repo uses pnpm.",
            "kind": "decision",
            "scope": "repo:memory",
            "tags": "build,tooling",
            "csrf_token": token,
        },
        follow_redirects=False,
    )
    assert created.status_code == 303
    location = created.headers["location"]
    assert location.startswith("/memories/") and "flash=Saved" in location

    detail = client.get(location.split("?")[0])
    assert detail.status_code == 200
    assert "This repo uses pnpm." in detail.text
    assert "repo:memory" in detail.text

    memory_path = location.split("?")[0]
    revision = re.search(r'name="revision" value="(\d+)"', detail.text)
    assert revision and revision.group(1) == "1"

    updated = client.post(
        memory_path,
        data={
            "title": "Package manager",
            "content": "This repo uses pnpm 10.",
            "kind": "decision",
            "scope": "repo:memory",
            "tags": "build",
            "revision": "1",
            "csrf_token": token,
        },
        follow_redirects=False,
    )
    assert updated.status_code == 303
    assert "pnpm 10." in client.get(memory_path).text

    deleted = client.post(
        f"{memory_path}/delete", data={"csrf_token": token}, follow_redirects=False
    )
    assert deleted.status_code == 303
    assert client.get(memory_path).status_code == 404
    assert "Nothing saved yet" in client.get("/").text


def test_stale_revision_returns_conflict(page: tuple[TestClient, str]) -> None:
    client, token = page
    created = client.post(
        "/memories",
        data={
            "title": "A",
            "content": "first",
            "kind": "note",
            "scope": "default",
            "tags": "",
            "csrf_token": token,
        },
        follow_redirects=False,
    )
    memory_path = created.headers["location"].split("?")[0]
    client.post(
        memory_path,
        data={
            "title": "A",
            "content": "second",
            "kind": "note",
            "scope": "default",
            "tags": "",
            "revision": "1",
            "csrf_token": token,
        },
        follow_redirects=False,
    )
    conflict = client.post(
        memory_path,
        data={
            "title": "A",
            "content": "third",
            "kind": "note",
            "scope": "default",
            "tags": "",
            "revision": "1",
            "csrf_token": token,
        },
        follow_redirects=False,
    )
    assert conflict.status_code == 409
    assert "changed elsewhere" in conflict.text


def test_blank_content_is_rejected(page: tuple[TestClient, str]) -> None:
    client, token = page
    response = client.post(
        "/memories",
        data={
            "title": "x",
            "content": "   ",
            "kind": "note",
            "scope": "default",
            "tags": "",
            "csrf_token": token,
        },
    )
    assert response.status_code == 422
    assert 'aria-invalid="true"' in response.text or "must not be blank" in response.text


def test_missing_csrf_is_rejected(page: tuple[TestClient, str]) -> None:
    client, _ = page
    response = client.post(
        "/memories",
        data={"title": "x", "content": "y", "kind": "note", "scope": "default", "tags": ""},
    )
    assert response.status_code == 400


def test_unknown_memory_returns_404(signed_in: TestClient) -> None:
    response = signed_in.get("/memories/does-not-exist")
    assert response.status_code == 404


def test_html_is_escaped(page: tuple[TestClient, str]) -> None:
    client, token = page
    client.post(
        "/memories",
        data={
            "title": XSS,
            "content": XSS,
            "kind": "note",
            "scope": "default",
            "tags": "",
            "csrf_token": token,
        },
        follow_redirects=False,
    )
    listing = client.get("/")
    assert XSS not in listing.text
    assert "&lt;script&gt;" in listing.text


def test_long_title_does_not_break_layout(page: tuple[TestClient, str]) -> None:
    client, token = page
    long_title = "a" * 200
    client.post(
        "/memories",
        data={
            "title": long_title,
            "content": "body",
            "kind": "note",
            "scope": "default",
            "tags": "one-really-long-tag-name-here",
            "csrf_token": token,
        },
        follow_redirects=False,
    )
    response = client.get("/")
    assert response.status_code == 200
    assert long_title in response.text


def test_search_and_clear_filters(page: tuple[TestClient, str]) -> None:
    client, token = page
    samples = [
        ("docker compose deployment", "decision"),
        ("uses uv for python", "preference"),
    ]
    for content, kind in samples:
        client.post(
            "/memories",
            data={
                "title": content,
                "content": content,
                "kind": kind,
                "scope": "default",
                "tags": "",
                "csrf_token": token,
            },
            follow_redirects=False,
        )
    found = client.get("/?q=docker")
    assert "docker compose deployment" in found.text
    assert "uses uv for python" not in found.text
    assert "Clear" in found.text

    none = client.get("/?q=zzzz")
    assert "No memories match these filters" in none.text
    assert "Clear filters" in none.text


def test_search_highlights_matches(page: tuple[TestClient, str]) -> None:
    client, token = page
    client.post(
        "/memories",
        data={
            "title": "Deployment",
            "content": "Everything runs in Docker Compose.",
            "kind": "decision",
            "scope": "default",
            "tags": "",
            "csrf_token": token,
        },
        follow_redirects=False,
    )
    response = client.get("/?q=docker")
    assert "<mark>" in response.text


def test_pagination_preserves_filters(page: tuple[TestClient, str]) -> None:
    client, token = page
    for index in range(22):
        client.post(
            "/memories",
            data={
                "title": f"docker {index}",
                "content": f"docker item {index}",
                "kind": "note",
                "scope": "default",
                "tags": "",
                "csrf_token": token,
            },
            follow_redirects=False,
        )
    first = client.get("/?q=docker&sort=title&direction=asc")
    assert "Page 1 of 2" in first.text
    match = re.search(r'href="(/\?[^"]*page=2[^"]*)"', first.text)
    assert match
    next_url = html_module.unescape(match.group(1))
    assert "q=docker" in next_url
    second = client.get(next_url)
    assert "Page 2 of 2" in second.text


def test_filters_render_facets(page: tuple[TestClient, str]) -> None:
    client, token = page
    client.post(
        "/memories",
        data={
            "title": "Facet",
            "content": "facet content",
            "kind": "fact",
            "scope": "repo:x",
            "tags": "alpha",
            "csrf_token": token,
        },
        follow_redirects=False,
    )
    response = client.get("/")
    assert 'value="repo:x"' in response.text
    assert 'value="alpha"' in response.text


def test_memory_card_links_to_filters_and_truncates_snippet(page: tuple[TestClient, str]) -> None:
    client, token = page
    client.post(
        "/memories",
        data={
            "title": "Long card",
            "content": "word " * 80,
            "kind": "fact",
            "scope": "repo:x",
            "tags": "alpha",
            "csrf_token": token,
        },
        follow_redirects=False,
    )
    response = client.get("/?q=word")
    text = html_module.unescape(response.text)
    assert 'href="/?q=word&scope=repo%3Ax' in text
    assert 'href="/?q=word&tag=alpha' in text
    assert 'href="/?q=word&kind=fact' in text

    plain = html_module.unescape(client.get("/").text)
    assert re.search(r'<a href="/" aria-current="page"', plain)
    assert "word…" in plain


def test_json_api_crud(signed_in: TestClient) -> None:
    token = csrf_from(signed_in.get("/").text)
    headers = {"x-csrf-token": token}

    created = signed_in.post(
        "/api/memories",
        json={"content": "JSON API fact", "kind": "fact", "scope": "api", "tags": "a,b"},
        headers=headers,
    )
    assert created.status_code == 201, created.text
    body = created.json()
    memory_id = body["id"]
    assert body["action"] == "created"

    fetched = signed_in.get(f"/api/memories/{memory_id}")
    assert fetched.status_code == 200
    assert fetched.json()["tags"] == ["a", "b"]

    listed = signed_in.get("/api/memories", params={"q": "JSON"})
    assert listed.status_code == 200
    assert listed.json()["total"] == 1

    patched = signed_in.patch(
        f"/api/memories/{memory_id}",
        json={"content": "JSON API fact edited", "expected_revision": 1},
        headers=headers,
    )
    assert patched.status_code == 200
    assert patched.json()["revision"] == 2

    stale = signed_in.patch(
        f"/api/memories/{memory_id}",
        json={"content": "stale", "expected_revision": 1},
        headers=headers,
    )
    assert stale.status_code == 409

    deleted = signed_in.delete(f"/api/memories/{memory_id}", headers=headers)
    assert deleted.status_code == 200
    assert deleted.json()["deleted"] is True

    missing = signed_in.get(f"/api/memories/{memory_id}")
    assert missing.status_code == 404


def test_json_api_requires_csrf_header(signed_in: TestClient) -> None:
    response = signed_in.post("/api/memories", json={"content": "no csrf"})
    assert response.status_code == 400


def test_json_api_requires_session(client: TestClient) -> None:
    assert client.get("/api/memories").status_code == 401


def test_body_size_limit(signed_in: TestClient) -> None:
    token = csrf_from(signed_in.get("/").text)
    response = signed_in.post(
        "/api/memories",
        json={"content": "x" * 400_000},
        headers={"x-csrf-token": token},
    )
    assert response.status_code == 413


def test_facets_and_stats_api(signed_in: TestClient, service) -> None:  # noqa: ANN001
    service.write(WriteRequest(content="stat fact", scope="repo:z", tags="t1"))
    facets = signed_in.get("/api/facets")
    assert facets.status_code == 200
    assert "repo:z" in facets.json()["scopes"]
    stats = signed_in.get("/api/stats")
    assert stats.status_code == 200
    assert stats.json()["total"] == 1


def test_delete_and_restore_from_cleanup(page: tuple[TestClient, str], service) -> None:  # noqa: ANN001
    client, token = page
    memory = service.write(WriteRequest(content="Deploys run on Fridays.", source="ui"))
    service.update(memory.id, UpdateRequest(content="Deploys run on Mondays."))
    detail = client.get(f"/memories/{memory.id}")
    assert "Revision 1" in detail.text and "Deploys run on Fridays." in detail.text

    client.post(f"/memories/{memory.id}/delete", data={"csrf_token": token})
    gone = client.get(f"/memories/{memory.id}")
    assert gone.status_code == 404 and "Restore it" in gone.text
    assert "Recently deleted" in client.get("/cleanup").text

    restored = client.post(
        "/cleanup/restore",
        data={"csrf_token": token, "memory_id": memory.id, "revision": "2"},
        follow_redirects=False,
    )
    assert restored.status_code == 303 and "Restored" in restored.headers["location"]
    assert service.get(memory.id).content == "Deploys run on Mondays."

    client.post(f"/memories/{memory.id}/restore", data={"csrf_token": token, "revision": "1"})
    assert service.get(memory.id).content == "Deploys run on Fridays."


def test_replaced_memory_is_hidden_by_default(page: tuple[TestClient, str], service) -> None:  # noqa: ANN001
    client, token = page
    old = service.get(
        service.write(WriteRequest(title="Old port", content="Server port 8000", source="ui")).id
    )
    new = service.write(WriteRequest(title="New port", content="Server port 8765", source="ui"))
    saved = client.post(
        f"/memories/{old.id}",
        data={
            "title": old.title,
            "content": old.content,
            "kind": old.kind,
            "scope": old.scope,
            "superseded_by": f"http://127.0.0.1:8765/memories/{new.id}/",
            "revision": "1",
            "csrf_token": token,
        },
        follow_redirects=False,
    )
    assert saved.status_code == 303
    assert service.get(old.id).superseded_by == new.id

    listing = client.get("/")
    assert "New port" in listing.text and "Old port" not in listing.text
    assert "Old port" in client.get("/?show=all").text
    assert "It was replaced by" in client.get(f"/memories/{old.id}").text
    assert "Old port" in client.get(f"/memories/{new.id}").text

    missing = client.post(
        f"/memories/{old.id}",
        data={
            "title": old.title,
            "content": old.content,
            "kind": old.kind,
            "scope": old.scope,
            "superseded_by": "nope",
            "revision": "1",
            "csrf_token": token,
        },
    )
    assert missing.status_code == 422
    assert "existing memory" in missing.text


def test_contradictions_need_llm(page: tuple[TestClient, str]) -> None:
    client, token = page
    response = client.post(
        "/cleanup/contradictions", data={"csrf_token": token}, follow_redirects=False
    )
    assert response.status_code == 303
    assert "not+configured" in response.headers["location"]


def test_conflict_keep_marks_other_replaced(page: tuple[TestClient, str], service) -> None:  # noqa: ANN001
    client, token = page
    first = service.write(WriteRequest(title="Port A", content="Port is 8000", source="ui"))
    second = service.write(WriteRequest(title="Port B", content="Port is 9000", source="ui"))

    def judge(title: str, content: str, candidates: list) -> WriteCheck:
        found = [memory.id for memory in candidates if memory.title.startswith("Port")]
        return WriteCheck(conflicts=found, reasons={i: "ports differ" for i in found})

    assert service.check_contradictions(judge) == (1, 0)
    suggestion = service.suggestions()[0]
    cleanup = client.get("/cleanup")
    assert "Keep this as current" in cleanup.text and "ports differ" in cleanup.text

    client.post(
        f"/cleanup/ai/{suggestion.id}/apply",
        data={"csrf_token": token, "keep": second.id},
    )
    assert service.get(first.id).superseded_by == second.id
    assert service.suggestions() == []


def test_import_can_mark_saved_memory_replaced(page: tuple[TestClient, str], service) -> None:  # noqa: ANN001
    client, token = page
    old = service.write(WriteRequest(title="Port", content="Port is 8000", scope="meetings")).id
    text = '[{"title": "Port", "content": "Port moved to 8765", "scope": "meetings"}]'
    response = client.post(
        "/import",
        data={"csrf_token": token, "text": text, "ids": "0", "replace": f"0:{old}"},
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert "marked+as+replaced" in response.headers["location"]
    assert service.get(old).superseded_by is not None
