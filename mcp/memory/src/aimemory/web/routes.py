"""Web UI and JSON API routes."""

from __future__ import annotations

import json
import logging
import math
import re
import threading
from datetime import UTC, datetime
from functools import partial
from html import escape
from pathlib import Path
from typing import Annotated, Any
from urllib.parse import quote, urlencode, urlparse

from fastapi import (
    APIRouter,
    Body,
    Depends,
    File,
    Form,
    HTTPException,
    Query,
    Request,
    UploadFile,
    status,
)
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates
from markupsafe import Markup

from ..config import Settings
from ..db import utcnow
from ..llm import find_same, review
from ..models import (
    KINDS,
    DeleteResult,
    ImportPreview,
    ImportResult,
    Memory,
    Page,
    ReviewCandidates,
    SearchResults,
    UpdateRequest,
    WriteRequest,
    normalize_files,
)
from ..prompts import import_prompt
from ..service import (
    STALE_DAYS,
    Conflict,
    MemoryError,
    MemoryService,
    NotFound,
    ValidationError,
    cleanup_prompt,
)
from .auth import CSRF_COOKIE, SESSION_COOKIE, SessionAuth, issue_csrf, verify_csrf

logger = logging.getLogger("aimemory.web")

TEMPLATES_DIR = Path(__file__).with_name("templates")
templates = Jinja2Templates(directory=str(TEMPLATES_DIR))

PER_PAGE = 20
IMPORT_SCOPE = "meetings"
DELETED_SHOWN = 10


def memory_id_from(value: str | None) -> str | None:
    """Accept a memory id or a pasted link to one; "" stays "" (it clears the field)."""
    if value is None:
        return None
    clean = value.strip().rstrip("/")
    return clean.rsplit("/", 1)[-1] if clean else ""


def memory_form(memory: Memory) -> dict[str, str]:
    return {
        "title": memory.title,
        "content": memory.content,
        "kind": memory.kind,
        "scope": memory.scope,
        "tags": ", ".join(memory.tags),
        "files": "\n".join(memory.files),
        "superseded_by": memory.superseded_by or "",
    }


class AuthRequired(Exception):
    """Raised by a route dependency when the session cookie is missing."""

    def __init__(self, target: str) -> None:
        self.target = target


class CsrfInvalid(Exception):
    """Raised when a form or API call carries a bad CSRF token."""


def humanize(value: datetime | None) -> str:
    if value is None:
        return "—"
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    seconds = int((datetime.now(UTC) - value).total_seconds())
    if seconds < 60:
        return "just now"
    if seconds < 3600:
        return f"{seconds // 60} min ago"
    if seconds < 86_400:
        return f"{seconds // 3600} h ago"
    if seconds < 7 * 86_400:
        return f"{seconds // 86_400} d ago"
    return value.strftime("%Y-%m-%d %H:%M")


templates.env.filters["humanize"] = humanize


def highlight(value: str) -> Markup:
    """Escape text, then mark the [match] ranges produced by FTS5 snippet()."""
    escaped = str(escape(value))
    marked = re.sub(r"\[([^\]]*)\]", r"<mark>\1</mark>", escaped)
    return Markup(marked)


templates.env.filters["highlight"] = highlight


def safe_next(target: str | None) -> str:
    if not target:
        return "/"
    parsed = urlparse(target)
    if parsed.scheme or parsed.netloc or not target.startswith("/"):
        return "/"
    return target


def query_string(**params: Any) -> str:
    clean = {key: value for key, value in params.items() if value not in (None, "")}
    return urlencode(clean)


class WebContext:
    """Request-scoped helpers shared by every route."""

    def __init__(self, settings: Settings, auth: SessionAuth, service: MemoryService) -> None:
        self.settings = settings
        self.auth = auth
        self.service = service
        self.ai_job: dict[str, Any] = {"running": False}
        self.ai_lock = threading.Lock()

    def user(self, request: Request) -> str | None:
        return self.auth.current_user(request)

    def file_href(self, scope: str, path: str) -> str | None:
        """vscode:// link for a stored path, or None when the checkout is unknown."""
        if path.startswith("/"):
            full = path
        else:
            root = self.settings.repo_root(scope)
            if root is None:
                return None
            full = f"{root}/{path}"
        return "vscode://file" + quote(full, safe="/")

    def render(
        self,
        request: Request,
        template: str,
        *,
        status_code: int = 200,
        **context: Any,
    ) -> HTMLResponse:
        base = {
            "request": request,
            "user": self.user(request),
            "auth_enabled": self.auth.enabled,
            "kinds": KINDS,
            "csrf_token": getattr(request.state, "csrf_token", ""),
            "flash": request.query_params.get("flash"),
            "file_href": self.file_href,
        }
        base.update(context)
        return templates.TemplateResponse(
            request=request, name=template, context=base, status_code=status_code
        )


def run_ai_review(ctx: WebContext, scope: str, memories: list[Memory]) -> None:
    """Background worker: ask the model for suggestions and store them."""
    job = ctx.ai_job
    try:
        items, failed = review(ctx.settings, memories)
        ctx.service.replace_suggestions(scope or None, items)
        job.update(error=None, found=len(items), failed=failed)
    except Exception as exc:
        logger.warning("AI review failed: %s", exc)
        job.update(error=str(exc)[:500] or exc.__class__.__name__, found=0, failed=0)
    finally:
        job.update(running=False, finished_at=utcnow())
        ctx.ai_lock.release()


def run_contradiction_check(ctx: WebContext, scope: str) -> None:
    """Background worker: compare each memory with its neighbours and store conflicts."""
    job = ctx.ai_job

    def progress(done: int, total: int) -> None:
        job.update(done=done, count=total)

    try:
        judge = partial(find_same, ctx.settings, timeout=ctx.settings.llm_timeout)
        found, failed = ctx.service.check_contradictions(judge, scope or None, progress)
        job.update(error=None, found=found, failed=failed)
    except Exception as exc:
        logger.warning("contradiction check failed: %s", exc)
        job.update(error=str(exc)[:500] or exc.__class__.__name__, found=0, failed=0)
    finally:
        job.update(running=False, finished_at=utcnow())
        ctx.ai_lock.release()


def build_router(ctx: WebContext) -> APIRouter:  # noqa: C901 - route table is the unit
    router = APIRouter()
    service = ctx.service

    def require_user(request: Request) -> str:
        user = ctx.user(request)
        if user is None:
            target = request.url.path
            if request.url.query:
                target = f"{target}?{request.url.query}"
            raise AuthRequired(target)
        return user

    def api_guard(request: Request) -> str:
        user = ctx.user(request)
        if user is None:
            raise HTTPException(status_code=401, detail="sign in required")
        return user

    def require_csrf(request: Request, token: str | None) -> None:
        if not verify_csrf(token, request.cookies.get(CSRF_COOKIE)):
            raise CsrfInvalid

    def form_error(
        request: Request,
        exc: Exception,
        title: str,
        content: str,
        kind: str,
        scope: str,
        tags: str,
        files: str,
        is_new: bool,
        memory_id: str | None = None,
        superseded_by: str = "",
    ) -> Response:
        memory = None
        if memory_id:
            try:
                memory = service.get(memory_id)
            except NotFound:
                memory = None
        message = str(exc).strip() or "That memory could not be saved."
        return ctx.render(
            request,
            "edit.html",
            status_code=422,
            memory=memory,
            form={
                "title": title,
                "content": content,
                "kind": kind,
                "scope": scope,
                "tags": tags,
                "files": files,
                "superseded_by": superseded_by,
            },
            error=message,
            is_new=is_new,
            **(detail_context(memory) if memory else {}),
        )

    def detail_context(memory: Memory) -> dict[str, Any]:
        successor = None
        if memory.superseded_by:
            try:
                successor = service.get(memory.superseded_by)
            except NotFound:
                successor = None
        return {
            "successor": successor,
            "replaces": service.replaced_by(memory.id),
            "history": service.history(memory.id),
        }

    # ---------------- auth ----------------

    @router.get("/login", response_class=HTMLResponse)
    def login_page(request: Request, next: str = "/") -> Response:
        if ctx.user(request) is not None:
            return RedirectResponse(safe_next(next), status_code=status.HTTP_303_SEE_OTHER)
        return ctx.render(
            request, "login.html", status_code=200, error=None, next_path=safe_next(next)
        )

    @router.post("/login", response_class=HTMLResponse)
    def login_submit(
        request: Request,
        password: Annotated[str, Form()] = "",
        next: Annotated[str, Form()] = "/",
        csrf_token: Annotated[str, Form()] = "",
    ) -> Response:
        require_csrf(request, csrf_token)
        key = ctx.auth.client_key(request)
        if not ctx.auth.throttle.check(key):
            return ctx.render(
                request,
                "login.html",
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                error="Too many attempts. Wait a few minutes and try again.",
                next_path=safe_next(next),
            )
        if not ctx.auth.verify_credential(password):
            ctx.auth.throttle.record_failure(key)
            return ctx.render(
                request,
                "login.html",
                status_code=status.HTTP_401_UNAUTHORIZED,
                error="That password is not correct.",
                next_path=safe_next(next),
            )
        ctx.auth.throttle.reset(key)
        response = RedirectResponse(safe_next(next), status_code=status.HTTP_303_SEE_OTHER)
        response.set_cookie(
            SESSION_COOKIE,
            ctx.auth.issue(),
            max_age=ctx.settings.session_max_age,
            httponly=True,
            samesite="strict",
            path="/",
        )
        return response

    @router.post("/logout")
    def logout(request: Request, csrf_token: Annotated[str, Form()] = "") -> Response:
        require_csrf(request, csrf_token)
        response = RedirectResponse("/login", status_code=status.HTTP_303_SEE_OTHER)
        response.delete_cookie(SESSION_COOKIE, path="/")
        return response

    # ---------------- HTML pages ----------------

    @router.get("/", response_class=HTMLResponse)
    def index(
        request: Request,
        q: str = "",
        scope: str = "",
        kind: str = "",
        tag: str = "",
        file: str = "",
        sort: str = "updated",
        direction: str = "desc",
        show: str = "",
        page: int = Query(default=1, ge=1),
        user: str = Depends(require_user),
    ) -> Response:
        show = "all" if show == "all" else ""
        result = service.page(
            include_superseded=show == "all",
            query=q,
            scope=scope or None,
            kind=kind or None,
            tag=tag or None,
            file=file or None,
            sort=sort,
            direction="asc" if direction == "asc" else "desc",
            page=page,
            per_page=PER_PAGE,
        )
        params = {
            "q": q,
            "scope": scope,
            "kind": kind,
            "tag": tag,
            "file": file,
            "sort": sort,
            "direction": direction,
            "show": show,
        }
        return ctx.render(
            request,
            "index.html",
            result=result,
            facets=service.facets(),
            filters=params,
            q=q,
            scope=scope,
            kind=kind,
            tag=tag,
            file=file,
            show=show,
            prev_url=f"/?{query_string(**params, page=page - 1)}" if page > 1 else None,
            next_url=f"/?{query_string(**params, page=page + 1)}" if page < result.pages else None,
            has_filters=any([q, scope, kind, tag, file, show]),
            more_filters=sum(1 for value in (scope, kind, tag, show) if value)
            + (sort != "updated"),
            filter_url=lambda **changes: f"/?{query_string(**{**params, **changes})}",
        )

    @router.get("/memories/new", response_class=HTMLResponse)
    def new_page(request: Request, user: str = Depends(require_user)) -> Response:
        return ctx.render(
            request,
            "edit.html",
            memory=None,
            form={
                "title": "",
                "content": "",
                "kind": "note",
                "scope": "default",
                "tags": "",
                "files": "",
                "superseded_by": "",
            },
            error=None,
            is_new=True,
        )

    @router.get("/memories/{memory_id}", response_class=HTMLResponse)
    def detail_page(
        request: Request, memory_id: str, user: str = Depends(require_user)
    ) -> Response:
        try:
            memory = service.get(memory_id)
        except NotFound:
            return not_found(request, memory_id)
        return ctx.render(
            request,
            "edit.html",
            memory=memory,
            form=memory_form(memory),
            error=None,
            is_new=False,
            **detail_context(memory),
        )

    def not_found(request: Request, memory_id: str) -> Response:
        try:
            history = service.history(memory_id)
        except NotFound:
            history = []
        return ctx.render(
            request, "not_found.html", status_code=404, memory_id=memory_id, history=history
        )

    @router.post("/memories", response_class=HTMLResponse)
    def create_memory(
        request: Request,
        title: Annotated[str, Form()] = "",
        content: Annotated[str, Form()] = "",
        kind: Annotated[str, Form()] = "note",
        scope: Annotated[str, Form()] = "default",
        tags: Annotated[str, Form()] = "",
        files: Annotated[str, Form()] = "",
        csrf_token: Annotated[str, Form()] = "",
        user: str = Depends(require_user),
    ) -> Response:
        require_csrf(request, csrf_token)
        try:
            result = service.write(
                WriteRequest(
                    content=content,
                    title=title or None,
                    kind=kind,  # type: ignore[arg-type]
                    scope=scope or "default",
                    tags=tags,
                    files=normalize_files(files),
                    source="ui",
                    allow_similar=True,
                )
            )
        except (MemoryError, ValueError) as exc:
            return form_error(request, exc, title, content, kind, scope, tags, files, True)
        return RedirectResponse(
            f"/memories/{result.id}?flash=Saved", status_code=status.HTTP_303_SEE_OTHER
        )

    @router.post("/memories/{memory_id}", response_class=HTMLResponse)
    def update_memory(
        request: Request,
        memory_id: str,
        title: Annotated[str, Form()] = "",
        content: Annotated[str, Form()] = "",
        kind: Annotated[str, Form()] = "note",
        scope: Annotated[str, Form()] = "default",
        tags: Annotated[str, Form()] = "",
        files: Annotated[str, Form()] = "",
        superseded_by: Annotated[str | None, Form()] = None,
        revision: Annotated[int, Form()] = 0,
        csrf_token: Annotated[str, Form()] = "",
        user: str = Depends(require_user),
    ) -> Response:
        require_csrf(request, csrf_token)
        successor = memory_id_from(superseded_by)
        try:
            memory = service.update(
                memory_id,
                UpdateRequest(
                    expected_revision=revision or None,
                    title=title,
                    content=content,
                    kind=kind,  # type: ignore[arg-type]
                    scope=scope or "default",
                    tags=tags,
                    files=normalize_files(files),
                    superseded_by=successor,
                ),
            )
        except NotFound as exc:
            if successor and str(exc).startswith(f"memory {successor} "):
                return form_error(
                    request,
                    ValidationError("“Replaced by” must be the id or link of an existing memory"),
                    title,
                    content,
                    kind,
                    scope,
                    tags,
                    files,
                    False,
                    memory_id,
                    superseded_by or "",
                )
            return not_found(request, memory_id)
        except Conflict as exc:
            current = service.get(memory_id)
            return ctx.render(
                request,
                "edit.html",
                status_code=status.HTTP_409_CONFLICT,
                memory=current,
                form=memory_form(current),
                error=f"{exc}. The version below is the current one; make your change again.",
                is_new=False,
                **detail_context(current),
            )
        except (MemoryError, ValueError) as exc:
            return form_error(
                request,
                exc,
                title,
                content,
                kind,
                scope,
                tags,
                files,
                False,
                memory_id,
                superseded_by or "",
            )
        return RedirectResponse(
            f"/memories/{memory.id}?flash=Saved", status_code=status.HTTP_303_SEE_OTHER
        )

    @router.post("/memories/{memory_id}/delete")
    def delete_memory(
        request: Request,
        memory_id: str,
        csrf_token: Annotated[str, Form()] = "",
        user: str = Depends(require_user),
    ) -> Response:
        require_csrf(request, csrf_token)
        try:
            service.delete(memory_id)
        except NotFound:
            return RedirectResponse(
                "/?flash=That+memory+was+already+deleted",
                status_code=status.HTTP_303_SEE_OTHER,
            )
        return RedirectResponse(
            "/?flash=Memory+deleted.+Restore+it+from+Clean+up+if+you+need+it+back",
            status_code=status.HTTP_303_SEE_OTHER,
        )

    @router.post("/memories/{memory_id}/restore")
    def restore_memory(
        request: Request,
        memory_id: str,
        revision: Annotated[int, Form()] = 0,
        csrf_token: Annotated[str, Form()] = "",
        user: str = Depends(require_user),
    ) -> Response:
        require_csrf(request, csrf_token)
        try:
            service.restore(memory_id, revision)
        except MemoryError as exc:
            message = str(exc)[:1].upper() + str(exc)[1:]
        else:
            message = f"Restored version {revision}. The replaced text is in the history."
        return RedirectResponse(
            f"/memories/{quote(memory_id)}?{query_string(flash=message)}",
            status_code=status.HTTP_303_SEE_OTHER,
        )

    # ---------------- cleanup ----------------

    def cleanup_redirect(scope: str, message: str) -> Response:
        return RedirectResponse(
            f"/cleanup?{query_string(scope=scope, flash=message)}",
            status_code=status.HTTP_303_SEE_OTHER,
        )

    def chosen(ids: list[str] | None, one: str) -> list[str]:
        if one:
            return [one]
        return [memory_id for memory_id in ids or [] if memory_id]

    def plural(count: int) -> str:
        return f"{count} memor{'y' if count == 1 else 'ies'}"

    @router.get("/cleanup", response_class=HTMLResponse)
    def cleanup_page(
        request: Request, scope: str = "", user: str = Depends(require_user)
    ) -> Response:
        return ctx.render(
            request,
            "cleanup.html",
            candidates=service.review_candidates(scope=scope or None),
            facets=service.facets(),
            scope=scope,
            agent_prompt=cleanup_prompt(scope or None),
            stale_days=STALE_DAYS,
            ai_enabled=ctx.settings.llm_enabled,
            ai_models=", ".join(ctx.settings.llm_model_list),
            ai_job=dict(ctx.ai_job),
            suggestions=service.suggestions(scope or None),
            deleted=service.deleted_memories(DELETED_SHOWN),
            history_days=ctx.settings.history_days,
        )

    @router.post("/cleanup/keep")
    def cleanup_keep(
        request: Request,
        ids: Annotated[list[str] | None, Form()] = None,
        one: Annotated[str, Form()] = "",
        scope: Annotated[str, Form()] = "",
        csrf_token: Annotated[str, Form()] = "",
        user: str = Depends(require_user),
    ) -> Response:
        require_csrf(request, csrf_token)
        selected = chosen(ids, one)
        if not selected:
            return cleanup_redirect(scope, "Select at least one memory first")
        count = service.mark_reviewed(selected)
        return cleanup_redirect(scope, f"Kept {plural(count)}. Hidden from cleanup for now.")

    @router.post("/cleanup/delete")
    def cleanup_delete(
        request: Request,
        ids: Annotated[list[str] | None, Form()] = None,
        one: Annotated[str, Form()] = "",
        scope: Annotated[str, Form()] = "",
        csrf_token: Annotated[str, Form()] = "",
        user: str = Depends(require_user),
    ) -> Response:
        require_csrf(request, csrf_token)
        selected = chosen(ids, one)
        if not selected:
            return cleanup_redirect(scope, "Select at least one memory first")
        count = service.delete_many(selected)
        return cleanup_redirect(scope, f"Deleted {plural(count)}")

    @router.post("/cleanup/merge")
    def cleanup_merge(
        request: Request,
        ids: Annotated[list[str] | None, Form()] = None,
        keep: Annotated[str, Form()] = "",
        scope: Annotated[str, Form()] = "",
        csrf_token: Annotated[str, Form()] = "",
        user: str = Depends(require_user),
    ) -> Response:
        require_csrf(request, csrf_token)
        members = chosen(ids, "")
        if not keep or keep not in members:
            return cleanup_redirect(scope, "Choose which memory to keep")
        try:
            memory = service.merge(keep, members)
        except NotFound:
            return cleanup_redirect(scope, "That memory was already deleted")
        removed = len(set(members)) - 1
        return cleanup_redirect(scope, f"Merged {plural(removed)} into “{memory.title}”")

    @router.post("/cleanup/ai")
    def cleanup_ai(
        request: Request,
        scope: Annotated[str, Form()] = "",
        csrf_token: Annotated[str, Form()] = "",
        user: str = Depends(require_user),
    ) -> Response:
        require_csrf(request, csrf_token)
        if not ctx.settings.llm_enabled:
            return cleanup_redirect(scope, "AI review is not configured")
        if not ctx.ai_lock.acquire(blocking=False):
            return cleanup_redirect(scope, "An AI review is already running")
        memories = service.live_memories(scope or None)
        if not memories:
            ctx.ai_lock.release()
            return cleanup_redirect(scope, "There are no memories to review")
        ctx.ai_job.clear()
        ctx.ai_job.update(
            task="review",
            running=True,
            scope=scope,
            count=len(memories),
            started_at=utcnow(),
            error=None,
        )
        threading.Thread(
            target=run_ai_review, args=(ctx, scope, memories), name="ai-review", daemon=True
        ).start()
        return cleanup_redirect(scope, f"AI review started for {plural(len(memories))}")

    @router.post("/cleanup/contradictions")
    def cleanup_contradictions(
        request: Request,
        scope: Annotated[str, Form()] = "",
        csrf_token: Annotated[str, Form()] = "",
        user: str = Depends(require_user),
    ) -> Response:
        require_csrf(request, csrf_token)
        if not ctx.settings.llm_enabled:
            return cleanup_redirect(scope, "AI is not configured")
        if not ctx.ai_lock.acquire(blocking=False):
            return cleanup_redirect(scope, "An AI check is already running")
        ctx.ai_job.clear()
        ctx.ai_job.update(
            task="contradictions",
            running=True,
            scope=scope,
            count=0,
            done=0,
            started_at=utcnow(),
            error=None,
        )
        threading.Thread(
            target=run_contradiction_check,
            args=(ctx, scope),
            name="contradiction-check",
            daemon=True,
        ).start()
        return cleanup_redirect(scope, "Contradiction check started")

    @router.post("/cleanup/ai/apply-all")
    def cleanup_ai_apply_all(
        request: Request,
        scope: Annotated[str, Form()] = "",
        csrf_token: Annotated[str, Form()] = "",
        user: str = Depends(require_user),
    ) -> Response:
        require_csrf(request, csrf_token)
        applied, failed = service.apply_suggestions(scope or None)
        parts = [
            f"{verb} {count}"
            for verb, count in (
                ("deleted", applied["delete"]),
                ("merged", applied["merge"]),
                ("rewrote", applied["rewrite"]),
            )
            if count
        ]
        if failed:
            parts.append(f"{failed} skipped because the memories changed")
        message = ", ".join(parts) if parts else "Nothing to apply"
        return cleanup_redirect(scope, message[:1].upper() + message[1:])

    @router.post("/cleanup/ai/{suggestion_id}/apply")
    def cleanup_ai_apply(
        request: Request,
        suggestion_id: int,
        scope: Annotated[str, Form()] = "",
        keep: Annotated[str, Form()] = "",
        csrf_token: Annotated[str, Form()] = "",
        user: str = Depends(require_user),
    ) -> Response:
        require_csrf(request, csrf_token)
        try:
            message = service.apply_suggestion(suggestion_id, keep or None)
        except MemoryError as exc:
            message = str(exc)[:1].upper() + str(exc)[1:]
        return cleanup_redirect(scope, message)

    @router.post("/cleanup/ai/{suggestion_id}/dismiss")
    def cleanup_ai_dismiss(
        request: Request,
        suggestion_id: int,
        scope: Annotated[str, Form()] = "",
        csrf_token: Annotated[str, Form()] = "",
        user: str = Depends(require_user),
    ) -> Response:
        require_csrf(request, csrf_token)
        service.dismiss_suggestion(suggestion_id)
        return cleanup_redirect(scope, "Suggestion dismissed")

    @router.post("/cleanup/restore")
    def cleanup_restore(
        request: Request,
        memory_id: Annotated[str, Form()] = "",
        revision: Annotated[int, Form()] = 0,
        scope: Annotated[str, Form()] = "",
        csrf_token: Annotated[str, Form()] = "",
        user: str = Depends(require_user),
    ) -> Response:
        require_csrf(request, csrf_token)
        try:
            memory = service.restore(memory_id, revision)
        except MemoryError as exc:
            return cleanup_redirect(scope, str(exc)[:1].upper() + str(exc)[1:])
        return cleanup_redirect(scope, f"Restored “{memory.title}”")

    # ---------------- import ----------------

    def render_import(
        request: Request,
        *,
        text: str = "",
        scope: str = IMPORT_SCOPE,
        items: list[ImportPreview] | None = None,
        error: str | None = None,
        status_code: int = 200,
    ) -> Response:
        return ctx.render(
            request,
            "import.html",
            status_code=status_code,
            prompt=import_prompt(scope or IMPORT_SCOPE),
            text=text,
            scope=scope,
            items=items,
            error=error,
            ai_check=service.same_as is not None,
        )

    @router.get("/import", response_class=HTMLResponse)
    def import_page(
        request: Request, scope: str = IMPORT_SCOPE, user: str = Depends(require_user)
    ) -> Response:
        return render_import(request, scope=scope.strip() or IMPORT_SCOPE)

    @router.post("/import/preview", response_class=HTMLResponse)
    async def import_preview(
        request: Request,
        text: Annotated[str, Form()] = "",
        scope: Annotated[str, Form()] = IMPORT_SCOPE,
        upload: Annotated[UploadFile | None, File()] = None,
        csrf_token: Annotated[str, Form()] = "",
        user: str = Depends(require_user),
    ) -> Response:
        require_csrf(request, csrf_token)
        scope = scope.strip() or IMPORT_SCOPE
        if upload is not None and upload.filename:
            raw = await upload.read()
            try:
                text = raw.decode("utf-8-sig")
            except UnicodeDecodeError:
                return render_import(
                    request,
                    scope=scope,
                    error=f"{upload.filename} is not a UTF-8 text file.",
                    status_code=422,
                )
        try:
            items = service.import_preview(text, scope)
        except ValidationError as exc:
            return render_import(request, text=text, scope=scope, error=str(exc), status_code=422)
        return render_import(request, text=text, scope=scope, items=items)

    @router.post("/import", response_class=HTMLResponse)
    def import_submit(
        request: Request,
        text: Annotated[str, Form()] = "",
        scope: Annotated[str, Form()] = IMPORT_SCOPE,
        ids: Annotated[list[int] | None, Form()] = None,
        replace: Annotated[list[str] | None, Form()] = None,
        csrf_token: Annotated[str, Form()] = "",
        user: str = Depends(require_user),
    ) -> Response:
        require_csrf(request, csrf_token)
        scope = scope.strip() or IMPORT_SCOPE
        # Each "replace" value is "<index>:<id>,<id>" for a conflict the user wants superseded.
        supersedes: dict[int, list[str]] = {}
        for value in replace or []:
            index, _, memory_ids = value.partition(":")
            if index.isdigit():
                supersedes[int(index)] = [item for item in memory_ids.split(",") if item]
        try:
            if not ids:
                items = service.import_preview(text, scope)
                return render_import(
                    request,
                    text=text,
                    scope=scope,
                    items=items,
                    error="Select at least one memory to import.",
                    status_code=422,
                )
            result = service.import_items(
                text, scope, picks=set(ids), allow_similar=True, supersedes=supersedes
            )
        except ValidationError as exc:
            return render_import(request, text=text, scope=scope, error=str(exc), status_code=422)
        parts = [f"Imported {plural(result.created)}"]
        if result.unchanged:
            parts.append(f"{result.unchanged} already saved")
        replaced = sum(len(item.superseded) for item in result.results)
        if replaced:
            parts.append(f"{plural(replaced)} marked as replaced")
        if result.invalid:
            parts.append(f"{result.invalid} invalid skipped")
        scopes = {item.memory.scope for item in result.results}
        target = scopes.pop() if len(scopes) == 1 else ""
        return RedirectResponse(
            f"/?{query_string(scope=target, flash=', '.join(parts))}",
            status_code=status.HTTP_303_SEE_OTHER,
        )

    # ---------------- JSON API ----------------

    def api_csrf(request: Request) -> None:
        token = request.headers.get("x-csrf-token")
        if not verify_csrf(token, request.cookies.get(CSRF_COOKIE)):
            raise HTTPException(status_code=400, detail="invalid CSRF token")

    @router.get("/api/memories")
    def api_list(
        request: Request,
        q: str = "",
        scope: str = "",
        kind: str = "",
        tag: str = "",
        file: str = "",
        limit: int = Query(default=20, ge=1, le=50),
        user: str = Depends(api_guard),
    ) -> SearchResults:
        return service.search(
            q,
            scope=scope or None,
            kind=kind or None,
            tag=tag or None,
            file=file or None,
            limit=limit,
        )

    @router.post("/api/memories", status_code=status.HTTP_201_CREATED)
    def api_create(request: Request, payload: WriteRequest, user: str = Depends(api_guard)) -> Any:
        api_csrf(request)
        return service.write(payload.model_copy(update={"source": "ui"}))

    @router.get("/api/memories/{memory_id}")
    def api_get(request: Request, memory_id: str, user: str = Depends(api_guard)) -> Memory:
        return service.get(memory_id)

    @router.patch("/api/memories/{memory_id}")
    def api_update(
        request: Request,
        memory_id: str,
        payload: UpdateRequest,
        user: str = Depends(api_guard),
    ) -> Memory:
        api_csrf(request)
        return service.update(memory_id, payload)

    @router.delete("/api/memories/{memory_id}")
    def api_delete(
        request: Request, memory_id: str, user: str = Depends(api_guard)
    ) -> DeleteResult:
        api_csrf(request)
        return service.delete(memory_id)

    @router.post("/api/import")
    def api_import(
        request: Request,
        payload: Annotated[list[Any] | dict[str, Any], Body()],
        scope: str = IMPORT_SCOPE,
        dry_run: bool = False,
        force: bool = False,
        user: str = Depends(api_guard),
    ) -> list[ImportPreview] | ImportResult:
        """Preview (dry_run) or import; similar memories are skipped unless force is set."""
        api_csrf(request)
        text = json.dumps(payload)
        if dry_run:
            return service.import_preview(text, scope or IMPORT_SCOPE)
        return service.import_items(text, scope or IMPORT_SCOPE, allow_similar=force)

    @router.get("/api/facets")
    def api_facets(request: Request, user: str = Depends(api_guard)) -> dict[str, Any]:
        return service.facets()

    @router.get("/api/stats")
    def api_stats(request: Request, user: str = Depends(api_guard)) -> dict[str, Any]:
        return service.stats()

    @router.get("/api/cleanup")
    def api_cleanup(
        request: Request, scope: str = "", user: str = Depends(api_guard)
    ) -> ReviewCandidates:
        return service.review_candidates(scope=scope or None)

    @router.get("/api/cleanup/ai")
    def api_cleanup_ai(request: Request, user: str = Depends(api_guard)) -> dict[str, Any]:
        return {"enabled": ctx.settings.llm_enabled, **ctx.ai_job}

    return router


def new_csrf_token(request: Request) -> str:
    token = request.cookies.get(CSRF_COOKIE)
    return token if token else issue_csrf()


def attach_csrf_cookie(request: Request, response: Response) -> Response:
    token: str | None = getattr(request.state, "csrf_token", None)
    if token and request.cookies.get(CSRF_COOKIE) != token:
        response.set_cookie(CSRF_COOKIE, token, httponly=False, samesite="strict", path="/")
    return response


def page_count(total: int, per_page: int) -> int:
    return max(1, math.ceil(total / per_page)) if total else 1


__all__ = [
    "AuthRequired",
    "CsrfInvalid",
    "Page",
    "WebContext",
    "attach_csrf_cookie",
    "build_router",
    "new_csrf_token",
    "page_count",
    "safe_next",
    "templates",
]
