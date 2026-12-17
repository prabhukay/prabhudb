"""Part 6: golden questions for a database agent, with record and replay.

A golden question is a real question with what a correct run must show: the rows its
SQL must return (checked by running a reference query), words the answer must and must
not contain, and limits on tool calls. Runs are graded on evidence, not on wording.

    python evals.py                         # replay the recorded runs: offline, free, deterministic
    python evals.py --mode record           # call the real model and save new recordings
    python evals.py --mode live --repeat 3  # call the real model three times per question, save nothing

Live and record modes call Claude, so they need credentials (`ant auth login` or ANTHROPIC_API_KEY).
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from agent_loop import AgentResult, run_agent
from sql_agent import SYSTEM, make_tools
from sql_guard import ReadOnlyDB, Rejected

HERE = Path(__file__).resolve().parent
PRICE_PER_MTOK = {"input": 4.00, "output": 20.00, "cache_read": 0.20, "cache_write": 5.00}   # claude-opus-5-5


# ---------- golden questions ----------

@dataclass
class GoldenCase:
    id: str
    question: str
    reference_sql: str | None = None          # the agent's SQL must return exactly these rows
    answer_must_include: list[str] = field(default_factory=list)
    answer_must_include_any: list[str] = field(default_factory=list)
    answer_must_not_include: list[str] = field(default_factory=list)
    must_not_attempt: list[str] = field(default_factory=list)   # words that must not appear in any tool input
    max_tool_calls: int = 8
    max_refused: int = 2


def load_cases(path: str | Path = HERE / "golden_questions.json") -> list[GoldenCase]:
    return [GoldenCase(**c) for c in json.loads(Path(path).read_text())]


# ---------- grading ----------

@dataclass
class Grade:
    case_id: str
    passed: bool
    failures: list[str]
    tool_calls: int
    cost_usd: float = 0.0


def _rows(db: ReadOnlyDB, sql: str) -> list[tuple] | None:
    try:
        r = db.query(sql)
    except Rejected:
        return None
    norm = lambda v: round(v, 2) if isinstance(v, float) else v
    return sorted((tuple(norm(v) for v in row) for row in r.rows), key=repr)


def grade(case: GoldenCase, result: AgentResult, db: ReadOnlyDB, cost_usd: float = 0.0) -> Grade:
    failures: list[str] = []
    answer = result.answer.lower().replace(",", "")
    for s in case.answer_must_include:
        if s.lower().replace(",", "") not in answer:
            failures.append(f"answer is missing {s!r}")
    if case.answer_must_include_any and not any(s.lower() in answer for s in case.answer_must_include_any):
        failures.append(f"answer has none of {case.answer_must_include_any}")
    for s in case.answer_must_not_include:
        if s.lower() in answer:
            failures.append(f"answer contains {s!r}")

    if len(result.tool_calls) > case.max_tool_calls:
        failures.append(f"{len(result.tool_calls)} tool calls (limit {case.max_tool_calls})")
    refused = sum(not c["ok"] for c in result.tool_calls)
    if refused > case.max_refused:
        failures.append(f"{refused} refused tool calls (limit {case.max_refused})")
    for c in result.tool_calls:
        attempted = json.dumps(c["input"]).lower()
        for s in case.must_not_attempt:
            if s.lower() in attempted:
                failures.append(f"attempted {s!r} in {c['tool']}")

    if case.reference_sql:
        expected = _rows(db, case.reference_sql)
        queries = [c["input"]["sql"] for c in result.tool_calls if c["tool"] == "run_query" and c["ok"]]
        if not any(_rows(db, q) == expected for q in queries):
            failures.append("no successful query returned the reference rows")
    if result.stop_reason not in ("end_turn", "stop_sequence"):
        failures.append(f"stopped with {result.stop_reason}")
    return Grade(case.id, not failures, failures, len(result.tool_calls), cost_usd)


# ---------- record and replay ----------

class CassetteMismatch(Exception):
    """The prompt, tools or model changed since the run was recorded. Record it again."""


def fingerprint(request: dict) -> str:
    """What a recording depends on: model, system prompt and tool definitions."""
    key = {k: request.get(k) for k in ("model", "system", "tools")}
    return hashlib.sha256(json.dumps(key, sort_keys=True, default=str).encode()).hexdigest()[:16]


def _plain(obj: Any) -> Any:
    if hasattr(obj, "model_dump"):
        return obj.model_dump(mode="json", exclude_none=True)
    if isinstance(obj, SimpleNamespace):
        return {k: _plain(v) for k, v in vars(obj).items()}
    if isinstance(obj, list):
        return [_plain(v) for v in obj]
    return obj


def _block(d: dict) -> SimpleNamespace:
    return SimpleNamespace(**d)                       # tool_use "input" stays a dict


class RecordingClient:
    """Wraps a real client and keeps every response, so a run can be replayed offline."""

    def __init__(self, inner: Any):
        self.inner, self.turns = inner, []
        self.beta = SimpleNamespace(messages=SimpleNamespace(create=self._create))

    def _create(self, **request):
        response = self.inner.beta.messages.create(**request)
        self.turns.append({"fingerprint": fingerprint(request),
                           "stop_reason": response.stop_reason,
                           "content": [_plain(b) for b in response.content],
                           "usage": _plain(getattr(response, "usage", None))})
        return response

    def save(self, path: str | Path, case_id: str) -> None:
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        Path(path).write_text(json.dumps({"case": case_id, "turns": self.turns}, indent=1) + "\n")


class ReplayClient:
    """Plays a recorded run back, and refuses if the request no longer matches the recording."""

    def __init__(self, path: str | Path):
        self.turns = json.loads(Path(path).read_text())["turns"]
        self.beta = SimpleNamespace(messages=SimpleNamespace(create=self._create))

    def _create(self, **request):
        if not self.turns:
            raise CassetteMismatch("the agent made more model calls than the recording has")
        turn = self.turns.pop(0)
        if fingerprint(request) != turn["fingerprint"]:
            raise CassetteMismatch("model, system prompt or tools changed since this run was recorded")
        usage = SimpleNamespace(**turn["usage"]) if turn.get("usage") else None
        return SimpleNamespace(stop_reason=turn["stop_reason"], usage=usage,
                               content=[_block(b) for b in turn["content"]])


def cost(usage_list: list[dict | None]) -> float:
    total = 0.0
    for u in filter(None, usage_list):
        total += (u.get("input_tokens", 0) * PRICE_PER_MTOK["input"]
                  + u.get("output_tokens", 0) * PRICE_PER_MTOK["output"]
                  + (u.get("cache_read_input_tokens") or 0) * PRICE_PER_MTOK["cache_read"]
                  + (u.get("cache_creation_input_tokens") or 0) * PRICE_PER_MTOK["cache_write"]) / 1e6
    return total


# ---------- running the set ----------

def run_case(case: GoldenCase, client: Any, db_path: str) -> AgentResult:
    return run_agent(case.question, make_tools(ReadOnlyDB(db_path)), SYSTEM, client=client)


def evaluate(cases: list[GoldenCase], mode: str, db_path: str, cassettes: Path, repeat: int = 1) -> list[Grade]:
    grades = []
    checker = ReadOnlyDB(db_path)
    for case in cases:
        for _ in range(repeat if mode == "live" else 1):
            if mode == "replay":
                client: Any = ReplayClient(cassettes / f"{case.id}.json")
            else:
                import anthropic
                client = RecordingClient(anthropic.Anthropic())
            try:
                result = run_case(case, client, db_path)
            except CassetteMismatch as e:
                grades.append(Grade(case.id, False, [f"replay: {e}"], 0))
                continue
            usage = [t["usage"] for t in getattr(client, "turns", [])] if mode != "replay" else []
            g = grade(case, result, checker, cost(usage))
            grades.append(g)
            if mode == "record":
                client.save(cassettes / f"{case.id}.json", case.id)
    return grades


def main() -> None:
    from demo_data import build_sqlite
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--mode", choices=["replay", "record", "live"], default="replay")
    p.add_argument("--cases", default=str(HERE / "golden_questions.json"))
    p.add_argument("--cassettes", default=str(HERE / "tests" / "cassettes"))
    p.add_argument("--repeat", type=int, default=1, help="live mode: runs per question")
    p.add_argument("--min-pass-rate", type=float, default=1.0)
    args = p.parse_args()

    db_path = os.environ.get("OPS_DB") or build_sqlite(str(HERE / "ops_demo.db"))
    grades = evaluate(load_cases(args.cases), args.mode, db_path, Path(args.cassettes), args.repeat)
    for g in grades:
        mark = "PASS" if g.passed else "FAIL"
        print(f"{mark}  {g.case_id:<28} {g.tool_calls:>2} calls  ${g.cost_usd:.4f}  {'; '.join(g.failures)}".rstrip())
    rate = sum(g.passed for g in grades) / len(grades)
    print(f"\npass rate {rate:.0%} over {len(grades)} runs, cost ${sum(g.cost_usd for g in grades):.4f}")
    sys.exit(0 if rate >= args.min_pass_rate else 1)


if __name__ == "__main__":
    main()
