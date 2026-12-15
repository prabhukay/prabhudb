import sqlite3
from datetime import timedelta

import pytest

import approval_queue as aq
from agent_loop import run_agent
from change_agent import SYSTEM
from demo_data import TODAY, build_sqlite
from fakes import FakeClient, reply, text, tool_use
from sql_agent import make_tools
from sql_guard import ReadOnlyDB


class Clock:
    def __init__(self):
        self.now = TODAY

    def __call__(self):
        return self.now


@pytest.fixture
def env(tmp_path):
    fleet = build_sqlite(str(tmp_path / "ops.db"))
    clock = Clock()
    notes = []
    q = aq.ApprovalQueue(str(tmp_path / "approvals.db"), fleet, clock=clock, notify=notes.append)
    return q, fleet, clock, notes


def count(fleet, sql, *args):
    with sqlite3.connect(fleet) as c:
        return c.execute(sql, args).fetchone()[0]


def test_propose_changes_nothing_and_notifies(env):
    q, fleet, _, notes = env
    before = count(fleet, "SELECT count(*) FROM backups")
    req = q.propose("queue_backup_rerun", {"instance": "billing-prod"}, "two failures", "agent:x")
    assert req["status"] == "pending" and req["approvals_needed"] == 1
    assert [b["status"] for b in req["evidence"]["backups_last_7_days"]] == ["success", "failed", "failed"]
    assert count(fleet, "SELECT count(*) FROM backups") == before
    assert "needs 1 approval" in notes[0]


def test_duplicate_proposal_returns_the_same_request(env):
    q, *_ = env
    a = q.propose("queue_backup_rerun", {"instance": "billing-prod"}, "r1", "agent:x")
    b = q.propose("queue_backup_rerun", {"instance": "billing-prod"}, "r2", "agent:x")
    assert a["id"] == b["id"]


@pytest.mark.parametrize("action,params,why", [
    ("queue_backup_rerun", {"instance": "catalog-prod"}, "no failed backup"),
    ("queue_backup_rerun", {"instance": "nope"}, "no instance"),
    ("prune_backup_records", {"instance": "orders-stage", "keep_days": 1}, "at least 7"),
    ("prune_backup_records", {"instance": "catalog-prod", "keep_days": 30}, "no backup records"),
    ("drop_table", {"table": "backups"}, "unknown action"),
    ("queue_backup_rerun", {"instance": "billing-prod", "sql": "x"}, "takes exactly"),
])
def test_bad_proposals_are_refused(env, action, params, why):
    q, *_ = env
    with pytest.raises(aq.Refused, match=why):
        q.propose(action, params, "test", "agent:x")


def test_approve_then_execute_once(env):
    q, fleet, _, _ = env
    req = q.propose("queue_backup_rerun", {"instance": "billing-prod"}, "r", "agent:x")
    approved = q.decide(req["id"], "alice", True, req["plan_hash"])
    assert approved["status"] == "approved" and approved["approved_by"] == ["alice"]
    done = q.execute(req["id"])
    assert done["status"] == "executed" and "queued backup job" in done["result"]
    assert count(fleet, "SELECT count(*) FROM backups WHERE status = 'queued'") == 1
    with pytest.raises(aq.Refused, match="not approved"):
        q.execute(req["id"])                                     # never twice


def test_agents_and_requesters_cannot_approve(env):
    q, *_ = env
    req = q.propose("queue_backup_rerun", {"instance": "billing-prod"}, "r", "alice")
    for who in ("alice", "agent:other", "Agent-2"):
        with pytest.raises(aq.Refused, match="cannot decide"):
            q.decide(req["id"], who, True, req["plan_hash"])


def test_approval_must_name_the_plan_it_read(env):
    q, *_ = env
    req = q.propose("queue_backup_rerun", {"instance": "billing-prod"}, "r", "agent:x")
    with pytest.raises(aq.Refused, match="plan hash"):
        q.decide(req["id"], "alice", True, "0000")


def test_high_risk_needs_two_different_people(env):
    q, fleet, _, _ = env
    req = q.propose("prune_backup_records", {"instance": "orders-stage", "keep_days": 7}, "old", "agent:x")
    assert req["risk"] == "high" and req["evidence"]["rows_to_delete"] == 1
    assert "DELETE FROM backups WHERE id IN" in req["preview"]
    assert q.decide(req["id"], "alice", True, req["plan_hash"])["status"] == "pending"
    with pytest.raises(aq.Refused, match="already decided"):
        q.decide(req["id"], "alice", True, req["plan_hash"])
    assert q.decide(req["id"], "bob", True, req["plan_hash"])["status"] == "approved"
    before = count(fleet, "SELECT count(*) FROM backups")
    assert q.execute(req["id"])["status"] == "executed"
    assert count(fleet, "SELECT count(*) FROM backups") == before - 1


def test_newest_successful_backup_is_never_pruned(env):
    q, fleet, clock, _ = env
    clock.now = TODAY + timedelta(days=60)                       # every record is now old
    req = q.propose("prune_backup_records", {"instance": "orders-prod", "keep_days": 7}, "old", "agent:x")
    newest_ok = count(fleet, "SELECT id FROM backups WHERE instance_id = 1 AND status = 'success' "
                             "ORDER BY started_at DESC LIMIT 1")
    assert req["evidence"]["newest_successful_backup_kept"] == newest_ok
    assert newest_ok not in [r["id"] for r in req["evidence"]["records"]]


def test_execution_refuses_when_data_changed_after_approval(env):
    q, fleet, clock, _ = env
    clock.now = TODAY + timedelta(days=5)
    req = q.propose("prune_backup_records", {"instance": "orders-prod", "keep_days": 7}, "old", "agent:x")
    assert req["evidence"]["rows_to_delete"] == 2
    for who in ("alice", "bob"):
        q.decide(req["id"], who, True, req["plan_hash"])
    with sqlite3.connect(fleet) as c:                             # someone loads an older record meanwhile
        c.execute("INSERT INTO backups (instance_id, started_at, status) VALUES (1, '2026-11-01 00:00:00', 'failed')")
    before = count(fleet, "SELECT count(*) FROM backups")
    done = q.execute(req["id"])
    assert done["status"] == "failed" and "data changed since approval" in done["result"]
    assert count(fleet, "SELECT count(*) FROM backups") == before


def test_rejection_and_expiry(env):
    q, _, clock, _ = env
    a = q.propose("queue_backup_rerun", {"instance": "billing-prod"}, "r", "agent:x")
    assert q.decide(a["id"], "bob", False, a["plan_hash"], "change freeze")["status"] == "rejected"
    with pytest.raises(aq.Refused, match="not approved"):
        q.execute(a["id"])
    b = q.propose("queue_backup_rerun", {"instance": "orders-prod"}, "r", "agent:x")
    clock.now = TODAY + aq.APPROVAL_TTL + timedelta(minutes=1)
    assert q.get(b["id"])["status"] == "expired"
    with pytest.raises(aq.Refused, match="expired"):
        q.decide(b["id"], "alice", True, b["plan_hash"])


def test_agent_proposes_but_cannot_execute(env):
    q, fleet, _, _ = env
    tools = make_tools(ReadOnlyDB(fleet)) + q.tools(requested_by="agent:change-agent")
    names = {t.name for t in tools}
    assert {"propose_queue_backup_rerun", "propose_prune_backup_records", "get_change_status"} <= names
    assert not any("approve" in n or "execute" in n for n in names)
    client = FakeClient([
        reply(tool_use("t1", "run_query", purpose="recent backups",
                       sql="SELECT b.status FROM backups b JOIN instances i ON i.id = b.instance_id "
                           "WHERE i.name = 'billing-prod' ORDER BY b.started_at DESC LIMIT 3"), stop="tool_use"),
        reply(tool_use("t2", "run_query", purpose="try to write", sql="UPDATE backups SET status = 'queued'"),
              stop="tool_use"),
        reply(tool_use("t3", "propose_queue_backup_rerun", instance="billing-prod",
                       reason="2 of the last 3 backups failed"), stop="tool_use"),
        reply(text("I proposed change request 1 to queue a backup of billing-prod. Nothing has run yet.")),
    ])
    result = run_agent("billing-prod backups keep failing", tools, SYSTEM, client=client)
    assert [c["ok"] for c in result.tool_calls] == [True, False, True]
    assert q.get(1)["status"] == "pending" and q.get(1)["requested_by"] == "agent:change-agent"
    assert count(fleet, "SELECT count(*) FROM backups WHERE status = 'queued'") == 0
    proposal_result = client.requests[-1]["messages"][-1]["content"][0]["content"]
    assert "Nothing has changed yet" in proposal_result
