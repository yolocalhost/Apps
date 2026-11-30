"""Prompt for an assistant that can read Teams and Outlook (e.g. Microsoft 365 Copilot)."""

from __future__ import annotations

IMPORT_PROMPT = """\
You can read my Microsoft Teams chats, channel posts, meeting transcripts and recaps, and my
Outlook mail and calendar. Extract what is worth remembering long-term and return it as JSON
that I will import into my personal memory store.

Period: the last 7 days
Focus: everything (or name a project, team, or person)

Extract
- Decisions that were agreed: what, who decided, and why if it was stated.
- Facts about projects, systems, environments, owners, people's roles, and processes.
- Commitments and deadlines that still matter after this week: who, what, by when.
- Preferences and conventions stated by me or my team ("we always ...", "do not ...").
- Reusable snippets: commands, internal tool names and URLs, non-secret configuration values.

Skip
- Greetings, thanks, scheduling back-and-forth, status pings, and things already resolved.
- Passwords, tokens, keys, connection strings, one-time codes, or anything that looks secret.
- Customer data and personal data (private phone numbers, addresses, health, HR, salary),
  and confidential HR or legal matters.
- Newsletters, automated notifications, and marketing mail.
- Repeats: when the same fact appears in several places, write it once with the latest state.

Write each memory like this
- One atomic fact, 1-4 sentences, understandable without the original thread.
- English, even when the source is in another language.
- Absolute dates (2026-11-19), never "tomorrow" or "next week".
- Full names and roles where they matter. Do not quote private messages verbatim.

Fields
- "title": short and specific, under 80 characters.
- "content": the memory itself.
- "kind": "decision", "fact", "preference", "snippet", or "note"
  ("note" is for useful but temporary items; notes expire after 30 days).
- "scope": "{scope}"; use "repo:<name>" only for a code repository I named.
- "tags": 2-5 lowercase comma-separated tags, always including "teams" or "outlook".
- "ttl_days": omit for lasting knowledge; for a deadline, the days until it stops mattering.
- "origin": where it came from, e.g. "Teams meeting 'Sprint review', 2026-11-19" or
  "Outlook: 'Re: Firewall change' from Jana Novak, 2026-11-18". No links.

Output
Return only one JSON array in a single json code block and nothing else, at most 40 items,
most important first. If nothing qualifies, return [].

[
  {{
    "title": "Firewall changes need a CAB ticket from 2026-12-01",
    "content": "From 2026-12-01 every firewall rule change needs an approved CAB ticket before \
the network team applies it. Decided by Peter Kral (network lead) to pass the ISO audit.",
    "kind": "decision",
    "scope": "{scope}",
    "tags": "outlook,firewall,change-management",
    "origin": "Outlook: 'Firewall change process' from Peter Kral, 2026-11-18"
  }}
]
"""


def import_prompt(scope: str = "meetings") -> str:
    return IMPORT_PROMPT.format(scope=scope)
