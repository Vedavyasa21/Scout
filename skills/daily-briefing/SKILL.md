---
name: daily-briefing
description: Summarize today's calendar, unread mail and system health in one short brief.
keywords: briefing, morning, calendar, inbox, today, agenda
---

# Daily briefing

Use this skill when the user asks for a briefing, a morning summary, or "what's
on today".

1. Call `use_category` with `workspace` before the first Workspace tool.
2. Call `calendar_list` with `days=1` and `max_results=10`.
3. Call `gmail_search` with `query="is:unread newer_than:1d"` and `max_results=5`.
4. Call `get_resource_usage` with `sample_seconds=0.2` only if the user asked
   about machine health too.
5. Reply in this order: meetings with times, unread mail that looks important,
   then one line about anything that failed or was unavailable.

Keep the whole brief under 150 words. Never invent an event or an email: if a
tool failed, say which one and why.
