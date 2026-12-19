"""Gomaa memory provider — per-turn recall through the local recall service.

Why a service and not a direct query: the gateway venv has no psycopg2, no numpy, no
sentence-transformers and no `gomaa`, and installing them there is the kind of change that breaks
on the next Hermes upgrade. `/opt/data/scripts/gomaa_recall_service.py` runs in the memory venv
with the warm model; this plugin only makes HTTP calls (`requests` is present).

Per-turn shape (agent/memory_provider.py contract):
  * `queue_prefetch()` runs the query OFF the turn, after the previous turn;
  * `prefetch()` returns that cached block, and makes at most one bounded live call when the topic
    changed. The host gives prefetch 8 s and blocks the turn, so never rely on that budget.
  * injected blocks are stamped into the user row and replayed every later request, so the block is
    capped (~1k chars) and titles already injected in this session are dropped.

Guards that matter in practice (each measured on the live fleet):
  * a turn whose text is host-generated (`[IMPORTANT: Background process…`, `[System note: …]`) is
    not a question about the user's history — querying it injects unrelated notes forever;
  * cron / subagent / flush sessions get a fresh provider per run, so recall there costs a query and
    returns notes with no conversation to use them in; only the primary context recalls;
  * dedupe must compare against the titles **actually rendered** after truncation, or a cut note is
    remembered as delivered and can never be injected again in that session.
"""

from __future__ import annotations

import logging
import re
import threading
import time
from typing import Any, Dict, List, Optional, Set

from agent.memory_provider import MemoryProvider, RecallStatus, spawn_context_thread

logger = logging.getLogger(__name__)

DEFAULT_URL = "http://127.0.0.1:8790"
TOP_K = 5
BUDGET_CHARS = 1500
CACHE_TTL_S = 900.0
LIVE_TIMEOUT = (0.3, 3.5)    # blocking prefetch: the turn waits (a 2.9s answer must still land)
BACKGROUND_TIMEOUT = (0.3, 5.0)   # queue_prefetch: nobody is waiting
#: Session-start block: short, because it runs on top of the per-turn call on the first turn.
SESSION_START_TIMEOUT = (0.3, 2.0)
MAX_BLOCK_CHARS = 1700
#: How long prefetch waits for the background call that is already asking the same question.
#: Waiting beats asking twice: at 700 chars a duplicate query cost 36 of 77 logged calls.
INFLIGHT_WAIT_S = 1.0
#: How many of the newest notes a fresh session opens with, independent of the first question.
SESSION_START_NOTES = 3
# Host-generated turn text: a process notice or a system note is not a question.
HOST_TEXT_PREFIXES = ("[important:", "[system note:", "[system:")


def _config() -> Dict[str, Any]:
    try:
        from hermes_cli.config import load_config
        section = (load_config() or {}).get("memory", {}) or {}
        block = section.get("gomaa") or {}
        return dict(block) if isinstance(block, dict) else {}
    except Exception:
        return {}


def _is_host_text(text: str) -> bool:
    return (text or "").lstrip().lower().startswith(HOST_TEXT_PREFIXES)


# A continuation is a turn that adds no topic. Recalling on it guesses a subject and injects
# unrelated history; the conversation itself already carries what "proceed" refers to.
CONTINUATIONS = {
    "proceed", "continue", "go", "go on", "next", "ok", "okay", "yes", "yeah", "yep",
    "do it", "resume", "elaborate", "explain", "more", "and", "so", "what now",
    "what should we do now", "fix it", "why", "how",
}


def _is_continuation(text: str) -> bool:
    t = " ".join((text or "").lower().strip().split())
    t = re.sub(r"^(please|pls|just|now)\s+", "", t)
    if not t:
        return True
    if t in CONTINUATIONS:
        return True
    words = t.split()
    return len(words) <= 2 and words[0] in {"proceed", "continue", "go", "next", "ok", "yes", "resume", "elaborate", "explain"}


def _tokens(text: str) -> Set[str]:
    return {t for t in "".join(c.lower() if c.isalnum() else " " for c in (text or "")).split()
            if len(t) > 2}


class GomaaMemoryProvider(MemoryProvider):
    def __init__(self) -> None:
        cfg = _config()
        self._url = str(cfg.get("url") or DEFAULT_URL).rstrip("/")
        self._top_k = int(cfg.get("top_k", TOP_K))
        self._budget = int(cfg.get("budget_chars", BUDGET_CHARS))
        self._session_id = ""
        self._agent_context = "primary"
        self._cache: Dict[str, Dict[str, Any]] = {}
        self._injected: Dict[str, Set[str]] = {}
        self._inflight: Dict[str, Dict[str, Any]] = {}
        self._last_count = 0
        self._last_label = ""

    # -- lifecycle ---------------------------------------------------------

    @property
    def name(self) -> str:
        return "gomaa"

    def is_available(self) -> bool:
        """Config only — a network probe here would silently disable recall for a whole session."""
        return bool(self._url)

    def unavailable_reason(self) -> str:
        return "memory.gomaa.url is not configured"

    def initialize(self, session_id: str, **kwargs) -> None:
        self._session_id = session_id or ""
        # "primary" | "subagent" | "cron" | "flush". Default to primary: an absent kwarg must
        # never silence memory, it must only fail to narrow it.
        self._agent_context = str(kwargs.get("agent_context") or "primary")

    def system_prompt_block(self) -> str:
        """Empty on purpose: MEMORY.md / USER.md are still injected by the built-in provider."""
        return ""

    def get_tool_schemas(self) -> List[Dict[str, Any]]:
        """None: the obsidian_memory MCP server already publishes the memory_* tools."""
        return []

    # -- retrieval ---------------------------------------------------------

    def _skip(self, query: str) -> bool:
        if not query or not query.strip():
            return True
        if self._agent_context != "primary":
            return True
        if _is_host_text(query):
            return True
        return _is_continuation(query)

    def _call(self, query: str, client=None, timeout=LIVE_TIMEOUT) -> Optional[Dict[str, Any]]:
        import requests
        try:
            r = (client or requests).post(
                f"{self._url}/recall",
                json={"query": query[:500], "top_k": self._top_k,
                      "budget_chars": self._budget, "client": f"provider:{self._agent_context}"},
                timeout=timeout,
            )
            if r.status_code == 200:
                return r.json()
        except Exception as exc:
            logger.debug("gomaa recall service call failed: %s", exc)
        return None

    def _call_recent(self) -> Optional[Dict[str, Any]]:
        """Newest notes for this agent — the session-start block, not a query result."""
        import requests
        try:
            r = requests.get(
                f"{self._url}/recent",
                params={"limit": SESSION_START_NOTES, "budget_chars": self._budget,
                        "client": f"provider:{self._agent_context}-start"},
                timeout=SESSION_START_TIMEOUT,
            )
            if r.status_code == 200:
                return r.json()
        except Exception as exc:
            logger.debug("gomaa session-start call failed: %s", exc)
        return None

    def queue_prefetch(self, query: str, *, session_id: str = "") -> None:
        """Background query after the turn; `prefetch()` consumes it on the next one."""
        sid = session_id or self._session_id
        if self._skip(query):
            return
        cached = self._cache.get(sid)
        if (cached and cached.get("block") and cached.get("query") == query
                and (time.time() - cached["ts"]) < CACHE_TTL_S):
            # Hermes calls this after EVERY turn with the same user text. Without this check the
            # answer already in hand is fetched again — that doubled the logged calls and made the
            # injection audit report one note as "injected 6 times in 24h" (measured 2026-12-18).
            return
        provider = self
        done = threading.Event()
        self._inflight[sid] = {"query": query, "event": done}

        def _run() -> None:
            try:
                res = provider._call(query, timeout=BACKGROUND_TIMEOUT)
                if res is not None:
                    provider._cache[sid] = {"query": query, "block": res.get("block") or "",
                                            "titles": res.get("titles") or [], "ts": time.time()}
            finally:
                done.set()
                current = provider._inflight.get(sid)
                if current is not None and current.get("event") is done:
                    provider._inflight.pop(sid, None)

        thread = spawn_context_thread(_run, name="gomaa-queue-prefetch")
        thread.start()

    def _await_inflight(self, sid: str, query: str) -> None:
        """Wait for a background call already asking this exact question instead of asking again."""
        pending = self._inflight.get(sid)
        if pending is None or pending.get("query") != query:
            return
        pending["event"].wait(INFLIGHT_WAIT_S)

    def prefetch(self, query: str, *, session_id: str = "") -> str:
        sid = session_id or self._session_id
        if self._skip(query):
            return ""
        cached = self._cache.get(sid)
        block = ""
        titles: List[str] = []
        fresh = cached and (time.time() - cached["ts"]) < CACHE_TTL_S
        if cached and fresh and cached.get("block"):
            overlap = _tokens(query) & _tokens(cached.get("query", ""))
            union = _tokens(query) | _tokens(cached.get("query", ""))
            if union and len(overlap) / len(union) >= 0.30:
                block, titles = cached["block"], list(cached.get("titles") or [])
        if not block:
            self._await_inflight(sid, query)
            cached = self._cache.get(sid)
            if cached and cached.get("block") and cached.get("query") == query:
                block, titles = cached["block"], list(cached.get("titles") or [])
        if not block:
            res = self._call(query)
            if res is None:
                logger.warning("gomaa recall unavailable for this turn (service slow or down)")
                if cached and cached.get("block"):
                    return ""      # never replay a block for a different question
                return ""
            block, titles = res.get("block") or "", list(res.get("titles") or [])
            self._cache[sid] = {"query": query, "block": block, "titles": titles, "ts": time.time()}
        pairs = list(zip(block.split("\n"), titles))
        if sid not in self._injected:
            # First turn of a session: open with the newest notes regardless of how the user
            # worded the question. Measured: a vague first message ("where did we leave off")
            # retrieves unrelated old notes, so recency must not depend on the query.
            rec = self._call_recent()
            if rec and rec.get("block"):
                rec_pairs = list(zip((rec.get("block") or "").split("\n"), rec.get("titles") or []))
                have = {t for _line, t in pairs}
                pairs = [p for p in rec_pairs if p[1] not in have] + pairs
        if not pairs:
            return ""

        already = self._injected.setdefault(sid, set())
        rendered: List[str] = []
        used = 0
        for line, title in pairs:
            if title in already:
                continue               # already paid for in this session
            add = len(line) + (1 if rendered else 0)
            if used + add > MAX_BLOCK_CHARS:
                break                  # only the titles actually returned count as injected
            rendered.append(line)
            used += add
            already.add(title)
        if not rendered:
            self._last_count = 0
            return ""
        self._last_count = len(rendered)
        return "Relevant stored notes:\n" + "\n".join(rendered)

    def recall_status(self) -> Optional[RecallStatus]:
        if not self._last_count:
            return None
        return RecallStatus(provider_label="Gomaa", count=self._last_count)

    def shutdown(self) -> None:
        self._cache.clear()


def register(ctx) -> None:
    ctx.register_memory_provider(GomaaMemoryProvider())
