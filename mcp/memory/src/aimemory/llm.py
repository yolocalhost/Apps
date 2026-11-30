"""Optional memory review by an OpenAI-compatible chat model (GLM, Qwen, Ollama, ...)."""

from __future__ import annotations

import json
import logging
import re
from typing import Any

import httpx

from .config import Settings
from .models import Memory, WriteCheck

logger = logging.getLogger("aimemory.llm")

ACTIONS = ("merge", "conflict", "delete", "rewrite")
SNIPPET_CHARS = 600
BATCH_CHARS = 40_000
WRITE_CHECK_CHARS = 1200
# Some reasoning models (GLM) ignore the no-thinking hint, so leave room for their reasoning.
WRITE_CHECK_TOKENS = 4000

REVIEW_PROMPT = """\
You review saved memories that AI coding agents (GitHub Copilot, Codex) read before every task.
The list must stay short, correct, and free of noise. The memories are numbered [1], [2], ...

Suggest only changes you are confident about:
- "merge": two or more memories state the same thing, even in different words. "keep" is the
  number of the most complete one. Set "content" to merged text only if the kept memory misses
  a fact from the others; otherwise null.
- "conflict": two or more memories contradict each other. Say in "reason" which one looks
  current (the newer "updated" date wins unless the text says otherwise).
- "delete": transient or low-value memories: task progress, status updates, logs, chat or
  session summaries, TODOs that are probably done, or facts with no lasting use. Dated
  decisions and meeting notes are history: delete them only when a newer memory supersedes them.
- "rewrite": one bloated or unclear memory. "content" is a shorter rewrite that keeps every
  fact, command, path, and name exactly.

Never invent facts. Leave memories that are fine alone; an empty list is a good answer.
Write "reason" as one short English sentence that names memories by topic, never by number.

Return only JSON:
{"suggestions": [{"action": "merge|conflict|delete|rewrite", "ids": [1, 2], "keep": 1,
"content": null, "reason": "..."}]}"""

SAME_PROMPT = """\
Compare a NEW memory with numbered EXISTING memories from the same knowledge base.
- "same": existing memories that already state every fact of the NEW memory (wording may differ).
  If the NEW memory adds any detail the existing one lacks (an extra number, ID, name, date,
  requirement, step or condition), it is NOT the same. Sharing a topic, project or requirement
  IDs is not enough.
- "conflict": existing memories that describe the same thing but with a different value, status,
  decision, name, date or count than the NEW memory, so both cannot be true at the same time.
  For each conflict give a short English "reason" naming the differing values, and "current":
  "new" or "existing" when the text or dates show which one is up to date, else "unknown".
Return only JSON: {"same": [numbers], "conflict": [{"number": n, "reason": "...",
"current": "new|existing|unknown"}]}."""


def parse_json_reply(text: str) -> dict[str, Any]:
    text = text.strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text)
    start, end = text.find("{"), text.rfind("}")
    if start == -1 or end == -1:
        raise ValueError("model reply contains no JSON object")
    data = json.loads(text[start : end + 1])
    if not isinstance(data, dict):
        raise ValueError("model reply is not a JSON object")
    return data


def chat_json(
    settings: Settings,
    system: str,
    user: str,
    *,
    max_tokens: int = 8000,
    timeout: float | None = None,
) -> dict[str, Any]:
    """Ask each configured model in turn and return the first valid JSON reply."""
    errors: list[str] = []
    for model in settings.llm_model_list:
        payload = {
            "model": model,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            "temperature": 0.1,
            "max_tokens": max_tokens,
            "response_format": {"type": "json_object"},
            # Reasoning models can otherwise spend the whole token budget thinking.
            "chat_template_kwargs": {"enable_thinking": False, "thinking": False},
        }
        try:
            response = httpx.post(
                f"{settings.llm_url.rstrip('/')}/chat/completions",
                json=payload,
                headers={"Authorization": f"Bearer {settings.llm_api_key}"},
                timeout=timeout or settings.llm_timeout,
            )
            response.raise_for_status()
            choice = response.json()["choices"][0]
            reply = choice["message"].get("content") or ""
            if not reply:
                raise ValueError(f"empty reply (finish_reason={choice.get('finish_reason')})")
            return parse_json_reply(reply)
        except httpx.HTTPStatusError as exc:
            errors.append(f"{model}: HTTP {exc.response.status_code} {exc.response.text[:200]}")
        except (httpx.HTTPError, ValueError, KeyError, IndexError, TypeError) as exc:
            errors.append(f"{model}: {exc}")
    raise RuntimeError("LLM request failed. " + " | ".join(errors))


def describe(
    number: int, memory: Memory, *, limit: int = SNIPPET_CHARS, scope: bool = False
) -> str:
    content = memory.content
    if len(content) > limit:
        content = content[:limit] + " […]"
    tags = ",".join(memory.tags) or "-"
    files = f" files={','.join(memory.files)}" if memory.files else ""
    where = f"scope={memory.scope} " if scope else ""
    return (
        f"[{number}] {where}kind={memory.kind} updated={memory.updated_at:%Y-%m-%d} "
        f"used={memory.use_count} tags={tags}{files} title={memory.title!r}\n{content}"
    )


def _scope_title(memory: Memory) -> tuple[str, str]:
    return memory.scope, memory.title.lower()


def batches(memories: list[Memory]) -> list[list[Memory]]:
    """Group memories by scope and split each scope into prompt-sized batches."""
    result: list[list[Memory]] = []
    current: list[Memory] = []
    size = 0
    for memory in sorted(memories, key=_scope_title):
        cost = min(len(memory.content), SNIPPET_CHARS) + len(memory.title) + 100
        if current and (memory.scope != current[0].scope or size + cost > BATCH_CHARS):
            result.append(current)
            current, size = [], 0
        current.append(memory)
        size += cost
    if current:
        result.append(current)
    return result


def _numbers(value: Any, count: int) -> list[int]:
    if not isinstance(value, list):
        return []
    numbers: list[int] = []
    for item in value:
        try:
            number = int(item)
        except (TypeError, ValueError):
            continue
        if 1 <= number <= count and number not in numbers:
            numbers.append(number)
    return numbers


def suggestion(
    action: str,
    memories: list[Memory],
    reason: str,
    keep_id: str | None = None,
    content: str = "",
) -> dict[str, Any]:
    return {
        "scope": memories[0].scope,
        "action": action,
        "revisions": {memory.id: memory.revision for memory in memories},
        "keep_id": keep_id,
        "content": content or None,
        "reason": reason,
    }


def name_references(reason: str, memories: list[Memory]) -> str:
    """Replace "[3]" style references, meaningless to the user, with memory titles."""

    def title_for(match: re.Match[str]) -> str:
        number = int(match.group(1))
        if not 1 <= number <= len(memories):
            return match.group(0)
        title = memories[number - 1].title
        return f"“{title[:60]}{'…' if len(title) > 60 else ''}”"

    return re.sub(r"\[(\d+)\]", title_for, reason)


def clean_suggestion(raw: Any, memories: list[Memory]) -> list[dict[str, Any]]:
    """Validate one model suggestion against the batch it was asked about."""
    if not isinstance(raw, dict):
        return []
    action = raw.get("action")
    numbers = _numbers(raw.get("ids"), len(memories))
    reason = name_references(str(raw.get("reason") or "").strip(), memories)[:400]
    content = raw.get("content")
    content = content.strip() if isinstance(content, str) else ""
    if action not in ACTIONS or not numbers or not reason:
        return []
    chosen = [memories[number - 1] for number in numbers]
    if action == "delete":
        return [suggestion("delete", [memory], reason) for memory in chosen]
    if action == "rewrite":
        if len(chosen) != 1 or not content or content == chosen[0].content:
            return []
        return [suggestion("rewrite", chosen, reason, content=content)]
    if len(chosen) < 2:
        return []
    if action == "conflict":
        return [suggestion("conflict", chosen, reason)]
    keep = _numbers([raw.get("keep")], len(memories))
    kept = memories[keep[0] - 1] if keep and keep[0] in numbers else chosen[0]
    if content == kept.content:
        content = ""
    return [suggestion("merge", chosen, reason, keep_id=kept.id, content=content)]


def review(settings: Settings, memories: list[Memory]) -> tuple[list[dict[str, Any]], int]:
    """Return validated suggestions and the number of batches that failed."""
    found: list[dict[str, Any]] = []
    groups = batches(memories)
    failed = 0
    last_error = ""
    for group in groups:
        listing = "\n\n".join(describe(number, memory) for number, memory in enumerate(group, 1))
        try:
            reply = chat_json(
                settings, REVIEW_PROMPT, f"Scope: {group[0].scope}\n\nMemories:\n\n{listing}"
            )
        except RuntimeError as exc:
            logger.warning("AI review of scope %s failed: %s", group[0].scope, exc)
            failed += 1
            last_error = str(exc)
            continue
        raw_items = reply.get("suggestions")
        used: set[str] = set()
        for raw in raw_items if isinstance(raw_items, list) else []:
            for item in clean_suggestion(raw, group):
                if used.isdisjoint(item["revisions"]):
                    used.update(item["revisions"])
                    found.append(item)
    if groups and failed == len(groups):
        raise RuntimeError(last_error)
    return found, failed


def find_same(
    settings: Settings,
    title: str,
    content: str,
    candidates: list[Memory],
    *,
    timeout: float | None = None,
) -> WriteCheck:
    """Ask the model which candidates repeat the new memory and which contradict it.

    ``timeout`` defaults to the short per-write limit; batch jobs pass a longer one.
    """
    if not candidates:
        return WriteCheck()
    listing = "\n\n".join(
        describe(number, memory, limit=WRITE_CHECK_CHARS, scope=True)
        for number, memory in enumerate(candidates, 1)
    )
    reply = chat_json(
        settings,
        SAME_PROMPT,
        f"New memory:\ntitle={title!r}\n{content[:WRITE_CHECK_CHARS]}\n\n"
        f"Existing memories:\n\n{listing}",
        max_tokens=WRITE_CHECK_TOKENS,
        timeout=timeout or min(settings.llm_timeout, settings.llm_write_timeout),
    )
    same = _numbers(reply.get("same"), len(candidates))
    check = WriteCheck(same=[candidates[n - 1].id for n in same])
    raw_conflicts = reply.get("conflict")
    for item in raw_conflicts if isinstance(raw_conflicts, list) else []:
        details = item if isinstance(item, dict) else {"number": item}
        numbers = _numbers([details.get("number")], len(candidates))
        if not numbers or numbers[0] in same:
            continue
        memory_id = candidates[numbers[0] - 1].id
        if memory_id in check.conflicts:
            continue
        check.conflicts.append(memory_id)
        reason = name_references(str(details.get("reason") or "").strip(), candidates)[:300]
        if reason:
            check.reasons[memory_id] = reason
        if details.get("current") in ("new", "existing"):
            check.current[memory_id] = details["current"]
    return check
