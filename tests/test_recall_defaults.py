"""The service script and the package must not drift on their request defaults.

Two copies of the same numbers is how a benchmark ends up measuring a code path no agent runs:
the live service is ``integrations/hermes-recall/gomaa_recall_service.py``, the package entry point
is :mod:`gomaa.recall_service`. The integration file is parsed rather than imported — importing it
pulls the whole memory stack and the launcher's environment.
"""

from __future__ import annotations

import inspect
import re
from pathlib import Path

from gomaa import recall_rank
from gomaa.recall_service import RecallService

SCRIPT = (Path(__file__).resolve().parents[1]
          / "integrations" / "hermes-recall" / "gomaa_recall_service.py")


def _script_constants() -> dict:
    text = SCRIPT.read_text(encoding="utf-8")
    return {name: int(value) for name, value in
            re.findall(r"^(DEFAULT_(?:TOP_K|BUDGET))\s*=\s*(\d+)", text, re.MULTILINE)}


def test_script_defaults_are_defined_and_wide_enough():
    constants = _script_constants()
    assert constants.get("DEFAULT_TOP_K", 0) >= 5
    assert constants.get("DEFAULT_BUDGET", 0) >= 1500


def test_package_and_script_agree_on_the_budget():
    constants = _script_constants()
    assert constants["DEFAULT_BUDGET"] == recall_rank.BUDGET_CHARS
    defaults = inspect.signature(RecallService.__init__).parameters
    assert defaults["budget_chars"].default == recall_rank.BUDGET_CHARS
    assert defaults["top_k"].default == constants["DEFAULT_TOP_K"]
