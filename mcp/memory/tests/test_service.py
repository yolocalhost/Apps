"""Service-layer behaviour."""

from __future__ import annotations

import pytest

from aimemory.models import UpdateRequest, WriteCheck, WriteRequest, normalize_tags
from aimemory.service import Conflict, MemoryService, NotFound, ValidationError


def test_write_and_get(service: MemoryService) -> None:
    result = service.write(WriteRequest(content="The build uses pnpm.", kind="fact", source="ui"))
    assert result.action == "created"
    assert result.memory.title.startswith("The build uses pnpm")
    fetched = service.get(result.id)
    assert fetched.content == "The build uses pnpm."


def test_write_is_idempotent_per_scope(service: MemoryService) -> None:
    first = service.write(WriteRequest(content="Uses pnpm", scope="repo:a"))
    second = service.write(WriteRequest(content="Uses   pnpm", scope="repo:a"))
    other = service.write(WriteRequest(content="Uses pnpm", scope="repo:b"))
    assert first.action == "created"
    assert second.action == "unchanged"
    assert second.id == first.id
    assert other.action == "created"
    assert other.id != first.id


def test_derived_title_uses_first_line(service: MemoryService) -> None:
    result = service.write(WriteRequest(content="# Decide on SQLite\n\nBecause it is local."))
    assert result.memory.title == "Decide on SQLite"


def test_search_ranks_and_filters(service: MemoryService) -> None:
    service.write(
        WriteRequest(
            content="Deployment uses Docker Compose with a named volume.",
            kind="decision",
            scope="repo:memory",
            tags="docker,deploy",
        )
    )
    service.write(
        WriteRequest(content="Prefer uv over pip.", kind="preference", tags="python,tooling")
    )
    hits = service.search("docker")
    assert hits.total == 1
    assert "Docker" in hits.results[0].snippet or "Docker" in hits.results[0].title
    assert service.search("docker", scope="repo:other").total == 0
    assert service.search("", kind="preference").total == 1
    assert service.search("", tag="tooling").total == 1
    assert service.search("", tag="missing").total == 0


def test_search_limit_is_clamped(service: MemoryService) -> None:
    for index in range(5):
        service.write(WriteRequest(content=f"fact number {index} about widgets"))
    assert len(service.search("widgets", limit=500).results) == 5
    assert len(service.search("widgets", limit=2).results) == 2


def test_update_bumps_revision_and_detects_conflict(service: MemoryService) -> None:
    created = service.write(WriteRequest(content="Original text"))
    updated = service.update(created.id, UpdateRequest(content="Edited text", expected_revision=1))
    assert updated.revision == 2
    assert updated.content == "Edited text"
    with pytest.raises(Conflict):
        service.update(created.id, UpdateRequest(content="Stale edit", expected_revision=1))


def test_update_rejects_duplicate_content(service: MemoryService) -> None:
    first = service.write(WriteRequest(content="Alpha"))
    service.write(WriteRequest(content="Beta"))
    with pytest.raises(ValidationError):
        service.update(first.id, UpdateRequest(content="Beta"))


def test_update_without_expected_revision_still_works(service: MemoryService) -> None:
    created = service.write(WriteRequest(content="Alpha"))
    updated = service.update(created.id, UpdateRequest(title="Renamed"))
    assert updated.title == "Renamed"
    assert updated.revision == 2


def test_delete_and_not_found(service: MemoryService) -> None:
    created = service.write(WriteRequest(content="Temporary"))
    assert service.delete(created.id).deleted is True
    with pytest.raises(NotFound):
        service.get(created.id)
    with pytest.raises(NotFound):
        service.delete(created.id)


def test_content_is_stored_verbatim(service: MemoryService) -> None:
    payload = "<script>alert('x')</script>\n\n`code`"
    created = service.write(WriteRequest(content=payload, title="<b>bold</b>"))
    stored = service.get(created.id)
    assert stored.content == payload
    assert stored.title == "<b>bold</b>"


def test_pagination_metadata(service: MemoryService) -> None:
    for index in range(25):
        service.write(WriteRequest(content=f"memory item {index:02d}"))
    page = service.page(page=1, per_page=10)
    assert page.total == 25
    assert page.pages == 3
    assert len(page.results) == 10
    assert page.page == 1


def test_expired_memories_are_hidden_and_purged(service: MemoryService) -> None:
    from datetime import timedelta

    from aimemory.db import utcnow

    service.write(
        WriteRequest(content="Old ephemeral note", expires_at=utcnow() - timedelta(minutes=1))
    )
    service.write(WriteRequest(content="Still useful"))
    assert service.page().total == 1
    assert service.purge_expired() == 1


def test_facets_and_stats(service: MemoryService) -> None:
    service.write(WriteRequest(content="one", scope="repo:a", kind="fact", tags="x,y"))
    service.write(WriteRequest(content="two", scope="default", kind="note", tags="y"))
    facets = service.facets()
    assert facets["scopes"] == ["default", "repo:a"]
    assert set(facets["tags"]) == {"x", "y"}
    stats = service.stats()
    assert stats["total"] == 2
    assert stats["by_scope"] == {"default": 1, "repo:a": 1}


def test_tag_normalisation() -> None:
    assert normalize_tags("B, a ,, a ") == "b,a"
    assert normalize_tags(["Alpha", "alpha", "Beta"]) == "alpha,beta"
    assert normalize_tags(None) == ""


def test_recent_returns_newest_first(service: MemoryService) -> None:
    first = service.write(WriteRequest(content="first"))
    second = service.write(WriteRequest(content="second"))
    service.update(first.id, UpdateRequest(content="first edited"))
    recent = service.recent(limit=2)
    assert recent[0].id == first.id
    assert recent[1].id == second.id


def _judge(same: tuple[str, ...] = (), conflicts: tuple[str, ...] = ()):
    """Fake model check that flags candidates by title."""

    def check(title: str, content: str, candidates: list) -> WriteCheck:
        ids = {memory.title: memory.id for memory in candidates}
        found = [ids[t] for t in conflicts if t in ids]
        return WriteCheck(
            same=[ids[t] for t in same if t in ids],
            conflicts=found,
            reasons={memory_id: "names differ" for memory_id in found},
        )

    return check


def _pair_judge(first: str, second: str, current: str | None = None):
    """Fake model check that finds two titles contradicting, whichever is asked as new."""

    def check(title: str, content: str, candidates: list) -> WriteCheck:
        other = {first: second, second: first}.get(title)
        found = [memory.id for memory in candidates if memory.title == other]
        verdict = {}
        if current:
            verdict = {memory_id: "new" if title == current else "existing" for memory_id in found}
        return WriteCheck(
            conflicts=found, reasons={i: "names differ" for i in found}, current=verdict
        )

    return check


def _seed(service: MemoryService) -> tuple[str, str]:
    local = service.write(
        WriteRequest(
            title="Scope naming",
            content="Data RBAC scopes are named ATdefault.",
            scope="repo:a",
            source="ui",
        )
    )
    other = service.write(
        WriteRequest(
            title="Scope naming meeting",
            content="Meeting: Data RBAC scopes are named ATdefault.",
            scope="meetings",
            source="ui",
        )
    )
    return local.id, other.id


def test_write_returns_conflict_without_storing(service: MemoryService) -> None:
    local, _ = _seed(service)
    service.same_as = _judge(conflicts=("Scope naming",))
    request = WriteRequest(content="Data RBAC scopes are named at_default.", scope="repo:a")
    result = service.write(request)
    assert result.action == "conflict"
    assert result.conflicts == [local]
    assert result.conflict_reasons == {local: "names differ"}
    assert service.stats()["total"] == 2
    forced = service.write(request.model_copy(update={"allow_similar": True}))
    assert forced.action == "created"


def test_write_reports_other_scopes_but_stores(service: MemoryService) -> None:
    local, other = _seed(service)
    service.same_as = _judge(same=("Scope naming meeting",), conflicts=("Scope naming",))
    result = service.write(
        WriteRequest(content="Data RBAC scopes are named ATdefault (doc).", scope="repo:b")
    )
    assert result.action == "created"
    assert set(result.other_scopes) == {local, other}


def test_review_flags_moderate_overlap_but_not_dates(service: MemoryService) -> None:
    service.write(
        WriteRequest(
            content="On 2026-11-30 Bindplane gateways run two replicas per cluster in prod",
            scope="repo:a",
        )
    )
    service.write(
        WriteRequest(
            content="Bindplane gateways in prod run two replicas per cluster behind a route",
            scope="repo:a",
            allow_similar=True,
        )
    )
    candidates = service.review_candidates()
    assert candidates.duplicates_total == 1
    assert all("Mentions a specific date" not in item.reasons for item in candidates.review)


def test_find_same_parses_same_and_conflict(service: MemoryService, settings, monkeypatch) -> None:
    from aimemory import llm

    first = service.write(WriteRequest(content="alpha fact")).memory
    second = service.write(WriteRequest(content="beta fact")).memory
    reply = {"same": [1], "conflict": [1, 2, 7]}
    monkeypatch.setattr(llm, "chat_json", lambda *args, **kwargs: reply)
    check = llm.find_same(settings, "t", "new", [first, second])
    assert check.same == [first.id]
    assert check.conflicts == [second.id]

    reply = {"same": [], "conflict": [{"number": 2, "reason": "[2] says 5", "current": "new"}]}
    check = llm.find_same(settings, "t", "new", [first, second])
    assert check.conflicts == [second.id]
    assert check.reasons == {second.id: "“beta fact” says 5"}
    assert check.current == {second.id: "new"}


def test_search_adds_partial_matches_when_few_match_every_word(service: MemoryService) -> None:
    service.write(WriteRequest(content="Deployment uses Docker Compose.", source="ui"))
    service.write(WriteRequest(content="Kubernetes cluster runs on AKS.", source="ui"))
    both = service.search("docker kubernetes")
    assert both.matched == "any"
    assert both.total == 2
    exact = service.search("docker compose")
    assert exact.matched == "all"
    assert [item.snippet for item in exact.results] == ["Deployment uses [Docker] [Compose]."]
    assert service.page(query="docker kubernetes").matched == "any"
    assert service.page(query="docker compose").total == 1


def test_history_and_restore(service: MemoryService) -> None:
    memory = service.write(WriteRequest(content="Port is 8000.", source="ui")).memory
    service.update(memory.id, UpdateRequest(content="Port is 8765."))
    service.delete(memory.id)
    history = service.history(memory.id)
    assert [(item.revision, item.change) for item in history] == [(2, "delete"), (1, "update")]
    assert [item.memory_id for item in service.deleted_memories()] == [memory.id]

    restored = service.restore(memory.id, 2)
    assert restored.content == "Port is 8765."
    assert restored.revision == 3
    assert service.deleted_memories() == []
    older = service.restore(memory.id, 1)
    assert older.content == "Port is 8000."
    assert service.history(memory.id)[0].change == "restore"
    with pytest.raises(NotFound):
        service.history("missing")


def test_unchanged_update_keeps_revision(service: MemoryService) -> None:
    memory = service.write(WriteRequest(content="Uses uv.", source="ui")).memory
    same = service.update(memory.id, UpdateRequest(content="Uses uv."))
    assert same.revision == memory.revision
    assert service.history(memory.id) == []


def test_supersedes_hides_old_memory_from_search(service: MemoryService) -> None:
    _seed(service)
    service.same_as = _judge(conflicts=("Scope naming",))
    old = service.search("ATdefault", scope="repo:a").results[0]
    new = service.write(
        WriteRequest(
            content="Data RBAC scopes are named at_default.", scope="repo:a", supersedes=[old.id]
        )
    )
    assert new.action == "created"
    assert new.superseded == [old.id]
    assert service.get(old.id).superseded_by == new.id
    assert [item.id for item in service.search("RBAC", scope="repo:a").results] == [new.id]
    hidden = service.search("RBAC", scope="repo:a", include_superseded=True)
    assert {item.id for item in hidden.results} == {old.id, new.id}

    with pytest.raises(ValidationError):
        service.update(new.id, UpdateRequest(superseded_by=old.id))
    current = service.update(old.id, UpdateRequest(superseded_by=""))
    assert current.superseded_by is None
    assert current.revision == 1
    with pytest.raises(NotFound):
        service.write(WriteRequest(content="x", supersedes=["missing"]))


def test_merge_moves_superseded_pointers_to_kept_memory(service: MemoryService) -> None:
    a = service.write(WriteRequest(content="alpha one", source="ui")).id
    b = service.write(WriteRequest(content="beta two", source="ui")).id
    c = service.write(WriteRequest(content="gamma three", source="ui")).id
    service.set_superseded([c], b)
    service.merge(a, [a, b])
    assert service.get(c).superseded_by == a
    assert service.history(b)[0].change == "merge"


def test_contradiction_check_and_apply(service: MemoryService) -> None:
    local, _ = _seed(service)
    newer = service.write(
        WriteRequest(
            title="Scope rename",
            content="Data RBAC scopes were renamed to at_default.",
            scope="repo:a",
            source="ui",
        )
    ).id
    progress: list[tuple[int, int]] = []
    found, failed = service.check_contradictions(
        _pair_judge("Scope naming", "Scope rename", current="Scope rename"),
        scope="repo:a",
        progress=lambda done, total: progress.append((done, total)),
    )
    assert (found, failed) == (1, 0)
    assert progress[-1][0] == progress[-1][1]
    suggestion = service.suggestions("repo:a")[0]
    assert suggestion.origin == "contradictions"
    assert suggestion.keep_id == newer

    service.replace_suggestions("repo:a", [], origin="review")
    assert len(service.suggestions("repo:a")) == 1
    service.apply_suggestion(suggestion.id)
    assert service.get(local).superseded_by == newer


def test_dismissed_conflict_is_not_reported_again(service: MemoryService) -> None:
    _seed(service)
    service.write(
        WriteRequest(
            title="Scope rename",
            content="Data RBAC scopes were renamed to at_default.",
            scope="repo:a",
            source="ui",
        )
    )
    judge = _pair_judge("Scope naming", "Scope rename")
    assert service.check_contradictions(judge, scope="repo:a") == (1, 0)
    suggestion = service.suggestions("repo:a")[0]
    assert suggestion.keep_id is None
    with pytest.raises(ValidationError):
        service.apply_suggestion(suggestion.id)
    service.dismiss_suggestion(suggestion.id)
    assert service.check_contradictions(judge, scope="repo:a") == (0, 0)


def test_import_checks_with_model_in_parallel(service: MemoryService) -> None:
    _seed(service)
    service.same_as = _judge(conflicts=("Scope naming",))
    text = (
        '[{"content": "Data RBAC scopes are named at_default.", "scope": "repo:a"},'
        ' {"content": "Bindplane runs two gateways.", "scope": "repo:a"}]'
    )
    preview = service.import_preview(text)
    assert [item.status for item in preview] == ["conflict", "new"]
    assert list(preview[0].reasons.values()) == ["names differ"]
    result = service.import_items(text)
    assert (result.conflict, result.created) == (1, 1)


def test_import_uses_the_batch_judge(service: MemoryService) -> None:
    _seed(service)
    service.same_as = _judge()
    service.batch_same_as = _judge(conflicts=("Scope naming",))
    text = '[{"content": "Data RBAC scopes are named at_default.", "scope": "repo:a"}]'
    assert service.import_preview(text)[0].status == "conflict"


def test_backup_if_due_keeps_newest(service: MemoryService, tmp_path, monkeypatch) -> None:
    from datetime import UTC, datetime, timedelta

    from aimemory import service as service_module

    service.write(WriteRequest(content="backed up", source="ui"))
    directory = tmp_path / "backups"
    stamp = datetime(2026, 1, 1, tzinfo=UTC)
    for hour in range(3):
        monkeypatch.setattr(service_module, "utcnow", lambda h=hour: stamp + timedelta(hours=h))
        service.backup(directory, keep=2)
    assert [path.name for path in service.backups(directory)] == [
        "memory-20260101-010000.db",
        "memory-20260101-020000.db",
    ]
    monkeypatch.undo()
    assert service.backup_if_due(directory, keep=2, interval_hours=24) is None
    assert service.backup_if_due(directory, keep=0, interval_hours=24) is None
    service.backup_dir = directory
    assert service.stats()["last_backup"] is not None
