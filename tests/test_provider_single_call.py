"""The per-turn provider must ask the recall service once per turn, not twice.

Run without the Hermes runtime: ``agent.memory_provider`` is stubbed before the provider file is
imported, because the integration module is shipped into an agent and cannot be unit-tested against
a real gateway here.
"""

from __future__ import annotations

import importlib.util
import sys
import threading
import time
import types
from pathlib import Path

import pytest

PROVIDER_PATH = (Path(__file__).resolve().parents[1]
                 / "integrations" / "hermes-memory-provider" / "gomaa_provider.py")


def _load_provider_module():
    if "agent.memory_provider" not in sys.modules:
        agent_pkg = types.ModuleType("agent")
        agent_pkg.__path__ = []                       # mark as a package
        memory_provider = types.ModuleType("agent.memory_provider")

        class MemoryProvider:                          # minimal stand-in for the real base class
            def __init__(self):
                self._agent_context = "primary"

        class RecallStatus:
            def __init__(self, **kwargs):
                self.__dict__.update(kwargs)

        def spawn_context_thread(target, name=""):
            return threading.Thread(target=target, name=name, daemon=True)

        memory_provider.MemoryProvider = MemoryProvider
        memory_provider.RecallStatus = RecallStatus
        memory_provider.spawn_context_thread = spawn_context_thread
        sys.modules["agent"] = agent_pkg
        sys.modules["agent.memory_provider"] = memory_provider

    module_name = "gomaa_provider_under_test"
    if module_name in sys.modules:
        return sys.modules[module_name]
    spec = importlib.util.spec_from_file_location(module_name, PROVIDER_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    sys.modules[module_name] = module
    return module


@pytest.fixture()
def provider_cls():
    return _load_provider_module().GomaaMemoryProvider


class _CountingProvider:
    """Subclass built at test time so the real class keeps its own counting-free _call."""

    @staticmethod
    def build(cls):
        class Counting(cls):
            def __init__(self):
                super().__init__()
                self.calls = []

            def _call(self, query, client=None, timeout=None):
                self.calls.append(query)
                time.sleep(0.05)                       # a real service call is not instant
                return {"block": "- a note", "titles": ["a note"]}

        return Counting()


def test_one_recall_call_per_turn(provider_cls):
    provider = _CountingProvider.build(provider_cls)
    provider.initialize("s1", agent_context="primary")
    q = "what is the standing goal for the client work"
    provider.queue_prefetch(q)
    block = provider.prefetch(q)
    assert len(provider.calls) == 1, f"expected one call, got {provider.calls}"
    assert "a note" in block


def test_a_different_question_still_queries(provider_cls):
    provider = _CountingProvider.build(provider_cls)
    provider.initialize("s1", agent_context="primary")
    first = "what is the standing goal for the client work"
    provider.queue_prefetch(first)
    assert "a note" in provider.prefetch(first)
    second = "which certificates expire next quarter in the erp stack"
    provider.prefetch(second)                          # no queue_prefetch for this one
    assert len(provider.calls) == 2, provider.calls     # it must ask, not replay the first block


class _SessionStartProvider:
    """Counts both the per-turn call and the once-per-session newest-notes call."""

    @staticmethod
    def build(cls):
        class Counting(cls):
            def __init__(self):
                super().__init__()
                self.calls = []
                self.recent_calls = 0

            def _call(self, query, client=None, timeout=None):
                self.calls.append(query)
                time.sleep(0.02)
                return {"block": "- query note", "titles": ["query note"]}

            def _call_recent(self):
                self.recent_calls += 1
                return {"block": "- Handoff 2026-12-15 rollout", "titles": ["Handoff 2026-12-15 rollout"]}

        return Counting()


def test_first_turn_of_a_session_opens_with_the_newest_notes(provider_cls):
    provider = _SessionStartProvider.build(provider_cls)
    provider.initialize("s1", agent_context="primary")
    first = "where did we leave off"
    provider.queue_prefetch(first)
    block = provider.prefetch(first)
    assert "Handoff 2026-12-15 rollout" in block
    assert provider.recent_calls == 1


def test_later_turns_do_not_re_ask_for_the_newest_notes(provider_cls):
    provider = _SessionStartProvider.build(provider_cls)
    provider.initialize("s1", agent_context="primary")
    provider.queue_prefetch("what is the state of the gomaa deployment")
    provider.prefetch("what is the state of the gomaa deployment")
    second = provider.prefetch("which certificates expire next quarter in the erp stack")
    assert provider.recent_calls == 1                      # asked once, at session start
    assert "Handoff 2026-12-15 rollout" not in second      # and never paid for twice


def test_queue_prefetch_skips_when_the_same_question_is_already_cached(provider_cls):
    """Hermes calls queue_prefetch after every turn with the same user text; asking again is waste."""
    provider = _CountingProvider.build(provider_cls)
    provider.initialize("s1", agent_context="primary")
    q = "what is the standing goal for the client work"
    provider.queue_prefetch(q)
    provider.prefetch(q)                       # first turn: one call, cache now warm
    after_first_turn = len(provider.calls)
    provider.queue_prefetch(q)                 # same text again, as the host does after the turn
    time.sleep(0.3)
    assert len(provider.calls) == after_first_turn
    assert provider._cache["s1"]["query"] == q


def test_constants_fit_three_notes():
    module = _load_provider_module()
    assert module.BUDGET_CHARS >= 1500
    assert module.MAX_BLOCK_CHARS >= module.BUDGET_CHARS
    assert module.TOP_K >= 5
