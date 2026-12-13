#!/usr/bin/env python3
"""Measure what an agent's per-turn recall actually returns — run this on the Docker host.

Every agent serves recall on 127.0.0.1:8790 inside its own container, so the bench talks to
`POST /recall` through `docker exec`: the endpoint the agents use, not an in-process import.

Read-only by construction: every store call on that path passes ``touch=False``, and the script
snapshots ``SUM(access_count)`` before and after to prove the bench changed nothing.

Usage:
    python3 scripts/recall_bench.py [--budget 1500] [--top-k 5] [--client bench]

Copy to the host first (it needs the docker CLI), e.g.:
    scp scripts/recall_bench.py vps:/tmp/ && ssh vps python3 /tmp/recall_bench.py --budget 1500

Reported per agent: notes rendered per answer, distinct first titles across the question set,
answers carrying three titles, truncation count, median characters, and whether a named stale
note appears. Acceptance for 4.0.10 lives in the fix plan: three notes per answer, a stale
current-state note absent from the top slot, and an unchanged access_count sum.
"""

from __future__ import annotations

import argparse
import json
import statistics
import subprocess
import sys
from pathlib import Path

PG_CONTAINER = "mo-graphify-obsidian-memory-postgres-1"
QUESTIONS_FILE = Path(__file__).resolve().parents[1] / "tests" / "fixtures" / "recall_questions.json"

#: agent -> (container, database). Extend when an agent joins the fleet.
AGENTS = {
    "old": ("hermes-assistant", "old_db"),
    "toy": ("hermes-agent", "toy_db"),
    "pencil": ("hermes-pentest", "pencil_db"),
    "candy": ("hermes-marketing", "candy_db"),
    "coin": ("hermes-trader", "trader_db"),
}


def resolve_questions_file(explicit: str = "") -> Path:
    """The script is copied to the host on its own, so do not assume it sits in the repo."""
    if explicit:
        return Path(explicit)
    candidates = [
        QUESTIONS_FILE,                              # repo layout: <repo>/scripts/../tests/fixtures
        Path.cwd() / "tests" / "fixtures" / "recall_questions.json",
        Path.cwd() / "recall_questions.json",
        Path("/tmp/recall_questions.json"),
    ]
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    raise SystemExit("cannot find recall_questions.json — pass --questions /path/to/recall_questions.json")


def load_questions(path: Path) -> list[str]:
    data = json.loads(path.read_text(encoding="utf-8"))
    questions = data["questions"] if isinstance(data, dict) else data
    if len(questions) < 5:
        raise SystemExit(f"need at least 5 frozen questions, found {len(questions)}")
    return list(questions)


def access_sum(db: str) -> str:
    run = subprocess.run(
        ["docker", "exec", PG_CONTAINER, "psql", "-U", "gomaa", "-d", db, "-tAc",
         "select coalesce(sum(access_count),0) from notes"],
        capture_output=True, text=True, timeout=120)
    return run.stdout.strip()


def ask(container: str, question: str, budget: int, top_k: int, client: str) -> dict:
    body = {"query": question, "top_k": top_k, "client": client}
    if budget:
        body["budget_chars"] = budget
    payload = json.dumps(body)
    run = subprocess.run(
        ["docker", "exec", container, "curl", "-s", "-m", "10", "-X", "POST",
         "http://127.0.0.1:8790/recall", "-H", "Content-Type: application/json", "-d", payload],
        capture_output=True, text=True, timeout=60)
    try:
        return json.loads(run.stdout)
    except json.JSONDecodeError:
        return {"error": (run.stdout or run.stderr)[:200]}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--budget", type=int, default=None,
                        help="budget_chars sent with each request (default: the service's own)")
    parser.add_argument("--top-k", type=int, default=5)
    parser.add_argument("--client", default="bench")
    parser.add_argument("--stale-marker", default="",
                        help="substring of a note that must NOT appear (e.g. an old version)")
    parser.add_argument("--json-out", default="")
    parser.add_argument("--questions", default="",
                        help="path to recall_questions.json when the script runs outside the repo")
    args = parser.parse_args()

    questions = load_questions(resolve_questions_file(args.questions))
    budget = args.budget if args.budget is not None else 0
    before = {agent: access_sum(db) for agent, (_c, db) in AGENTS.items()}
    report = {"budget": budget or "(service default)", "top_k": args.top_k,
              "questions": len(questions), "agents": {}}

    print(f"{'agent':7s} {'notes/answer':14s} {'distinct 1st':13s} {'3-title':9s} "
          f"{'trunc':6s} {'median chars':13s} stale")
    for agent, (container, _db) in AGENTS.items():
        rows = []
        for question in questions:
            data = ask(container, question, budget, args.top_k, args.client)
            block = data.get("block") or ""
            titles = data.get("titles") or []
            rows.append({"q": question, "titles": titles, "chars": len(block),
                         "truncated": "…" in block, "error": data.get("error")})
        report["agents"][agent] = rows
        firsts = {r["titles"][0] for r in rows if r["titles"]}
        three = sum(1 for r in rows if len(r["titles"]) >= 3)
        trunc = sum(r["truncated"] for r in rows)
        median_chars = statistics.median(r["chars"] for r in rows) if rows else 0
        stale = sum(1 for r in rows
                    if args.stale_marker and any(args.stale_marker in (t or "") for t in r["titles"]))
        print(f"{agent:7s} {sorted({len(r['titles']) for r in rows})!s:14s} {len(firsts):2d}/{len(rows):<9d} "
              f"{three:2d}/{len(rows):<6d} {trunc:3d}/{len(rows):<2d} {median_chars:8.0f}      "
              f"{stale}/{len(rows)}")

    after = {agent: access_sum(db) for agent, (_c, db) in AGENTS.items()}
    report["access_sum"] = {"before": before, "after": after}
    unchanged = before == after
    print(f"\naccess_count sums unchanged: {unchanged} ({before})")
    if args.json_out:
        Path(args.json_out).write_text(json.dumps(report, indent=1), encoding="utf-8")
        print(f"wrote {args.json_out}")
    return 0 if unchanged else 1


if __name__ == "__main__":
    sys.exit(main())
