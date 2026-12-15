"""Part 5: human approval for database changes.

The agent never changes the database. It can only *propose* one of a few typed actions.
A proposal is planned against the current data (what exactly would change, and the
evidence for it), stored in a queue, and waits for people to approve it. Only then does a
separate executor run it, once, after checking that the data still matches what was approved.

    python approval_queue.py list
    python approval_queue.py show 1
    python approval_queue.py approve 1 --as alice --hash 3f2a9c...
    python approval_queue.py reject 1 --as bob --note "wait for the change freeze to end"
    python approval_queue.py execute 1
"""
from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
import sqlite3
import sys
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

from agent_loop import Tool, ToolError

log = logging.getLogger("approvals")

APPROVAL_TTL = timedelta(hours=24)        # an unanswered proposal expires
MIN_KEEP_DAYS = 7                         # policy: never prune backup records newer than this

QUEUE_SCHEMA = """
CREATE TABLE IF NOT EXISTS change_requests (
    id               INTEGER PRIMARY KEY,
    created_at       TEXT NOT NULL,
    expires_at       TEXT NOT NULL,
    requested_by     TEXT NOT NULL,
    action           TEXT NOT NULL,
    params           TEXT NOT NULL,          -- canonical JSON
    reason           TEXT NOT NULL,
    evidence         TEXT NOT NULL,          -- JSON, shown to the approver
    preview          TEXT NOT NULL,          -- what will happen, in words and SQL
    risk             TEXT NOT NULL CHECK (risk IN ('low', 'high')),
    approvals_needed INTEGER NOT NULL,
    plan_hash        TEXT NOT NULL,          -- binds approvals to this exact plan
    status           TEXT NOT NULL CHECK (status IN
                     ('pending', 'approved', 'rejected', 'expired', 'executing', 'executed', 'failed')),
    result           TEXT,
    finished_at      TEXT
);
CREATE TABLE IF NOT EXISTS decisions (
    request_id  INTEGER NOT NULL REFERENCES change_requests(id),
    approver    TEXT NOT NULL,
    decision    TEXT NOT NULL CHECK (decision IN ('approve', 'reject')),
    plan_hash   TEXT NOT NULL,
    note        TEXT,
    decided_at  TEXT NOT NULL,
    PRIMARY KEY (request_id, approver)
);
"""


class Refused(Exception):
    """A proposal or decision was refused. The message is safe to show."""


@dataclass
class Plan:
    """What an action would do right now, computed from the data, not from the model."""
    evidence: dict
    preview: str
    pin: dict = field(default_factory=dict)   # the facts execution must find unchanged


@dataclass
class Action:
    name: str
    description: str
    params_schema: dict                       # JSON schema properties for the parameters
    risk: str                                 # 'low' or 'high'
    approvals_needed: int
    plan: Callable[[sqlite3.Connection, dict, datetime], Plan]
    execute: Callable[[sqlite3.Connection, dict, Plan], str]


# ---------- the actions ----------

def _instance(conn: sqlite3.Connection, name: str) -> tuple[int, str]:
    row = conn.execute("SELECT id, env FROM instances WHERE name = ?", (name,)).fetchone()
    if not row:
        raise Refused(f"no instance named {name!r}")
    return row


def plan_backup_rerun(conn: sqlite3.Connection, p: dict, now: datetime) -> Plan:
    inst_id, env = _instance(conn, p["instance"])
    since = (now - timedelta(days=7)).strftime("%Y-%m-%d %H:%M:%S")
    recent = conn.execute(
        "SELECT id, started_at, status FROM backups WHERE instance_id = ? AND started_at >= ? "
        "ORDER BY started_at DESC", (inst_id, since)).fetchall()
    failed = [r for r in recent if r[2] == "failed"]
    if not failed:
        raise Refused(f"{p['instance']} has no failed backup in the last 7 days; nothing to re-run")
    if any(r[2] == "queued" for r in recent):
        raise Refused(f"a backup of {p['instance']} is already queued")
    return Plan(
        evidence={"instance": p["instance"], "env": env,
                  "backups_last_7_days": [{"id": r[0], "started_at": r[1], "status": r[2]} for r in recent]},
        preview=(f"Queue one backup job for {p['instance']} ({env}).\n"
                 "INSERT INTO backups (instance_id, started_at, status) VALUES (?, ?, 'queued')"),
        pin={"instance_id": inst_id, "latest_failed_backup_id": failed[0][0]},
    )


def run_backup_rerun(conn: sqlite3.Connection, p: dict, plan: Plan) -> str:
    cur = conn.execute(
        "INSERT INTO backups (instance_id, started_at, status) VALUES (?, datetime('now'), 'queued')",
        (plan.pin["instance_id"],))
    return f"queued backup job {cur.lastrowid} for {p['instance']}"


def plan_prune_backups(conn: sqlite3.Connection, p: dict, now: datetime) -> Plan:
    if p["keep_days"] < MIN_KEEP_DAYS:
        raise Refused(f"keep_days must be at least {MIN_KEEP_DAYS}")
    inst_id, env = _instance(conn, p["instance"])
    cutoff = (now - timedelta(days=p["keep_days"])).strftime("%Y-%m-%d %H:%M:%S")
    row = conn.execute("SELECT id FROM backups WHERE instance_id = ? AND status = 'success' "
                       "ORDER BY started_at DESC LIMIT 1", (inst_id,)).fetchone()
    newest_ok = row[0] if row else None
    rows = conn.execute(
        "SELECT id, started_at, status FROM backups WHERE instance_id = ? AND started_at < ? "
        "AND id IS NOT ? ORDER BY started_at", (inst_id, cutoff, newest_ok)).fetchall()
    if not rows:
        raise Refused(f"no backup records of {p['instance']} are older than {p['keep_days']} days")
    ids = [r[0] for r in rows]
    return Plan(
        evidence={"instance": p["instance"], "env": env, "cutoff": cutoff, "rows_to_delete": len(rows),
                  "records": [{"id": r[0], "started_at": r[1], "status": r[2]} for r in rows],
                  "newest_successful_backup_kept": newest_ok},
        preview=(f"Delete {len(rows)} backup catalog record(s) of {p['instance']} ({env}) older than "
                 f"{cutoff}. The newest successful backup is kept.\n"
                 f"DELETE FROM backups WHERE id IN ({', '.join(map(str, ids))})"),
        pin={"ids": ids},                      # approve rows, not a predicate
    )


def run_prune_backups(conn: sqlite3.Connection, p: dict, plan: Plan) -> str:
    ids = plan.pin["ids"]
    cur = conn.execute(f"DELETE FROM backups WHERE id IN ({','.join('?' * len(ids))})", ids)
    if cur.rowcount != len(ids):
        raise Refused(f"expected to delete {len(ids)} rows, would delete {cur.rowcount}")
    return f"deleted {cur.rowcount} backup record(s) of {p['instance']}"


ACTIONS: dict[str, Action] = {a.name: a for a in [
    Action("queue_backup_rerun",
           "Queue a new backup job for an instance that had a failed backup in the last 7 days.",
           {"instance": {"type": "string", "description": "Instance name, e.g. billing-prod."}},
           risk="low", approvals_needed=1, plan=plan_backup_rerun, execute=run_backup_rerun),
    Action("prune_backup_records",
           f"Delete backup catalog records older than keep_days (minimum {MIN_KEEP_DAYS}). "
           "The newest successful backup is always kept.",
           {"instance": {"type": "string"},
            "keep_days": {"type": "integer", "description": f"At least {MIN_KEEP_DAYS}."}},
           risk="high", approvals_needed=2, plan=plan_prune_backups, execute=run_prune_backups),
]}


# ---------- the queue ----------

def canonical(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), default=str)


def utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


class ApprovalQueue:
    """The queue lives in its own database. The agent's read-only connection cannot see it."""

    def __init__(self, queue_path: str, fleet_path: str, clock: Callable[[], datetime] = utcnow,
                 notify: Callable[[str], None] | None = None):
        self.q = sqlite3.connect(queue_path, isolation_level=None)      # autocommit; explicit BEGINs
        self.q.executescript(QUEUE_SCHEMA)
        self.fleet_path, self.clock = fleet_path, clock
        self.notify = notify or (lambda msg: log.info("NOTIFY %s", msg))

    def _reader(self) -> sqlite3.Connection:
        return sqlite3.connect(f"file:{self.fleet_path}?mode=ro", uri=True)

    @staticmethod
    def _plan_hash(action: str, params: dict, plan: Plan) -> str:
        return hashlib.sha256(canonical([action, params, plan.pin]).encode()).hexdigest()[:16]

    # -- called by the agent's tool --

    def propose(self, action: str, params: dict, reason: str, requested_by: str) -> dict:
        if action not in ACTIONS:
            raise Refused(f"unknown action {action!r}")
        a = ACTIONS[action]
        if set(params) != set(a.params_schema):
            raise Refused(f"{action} takes exactly {sorted(a.params_schema)}")
        now = self.clock()
        with self._reader() as conn:
            plan = a.plan(conn, params, now)
        h = self._plan_hash(action, params, plan)
        dup = self.q.execute("SELECT id FROM change_requests WHERE plan_hash = ? AND status = 'pending'",
                             (h,)).fetchone()
        if dup:
            return self.get(dup[0])
        cur = self.q.execute(
            "INSERT INTO change_requests (created_at, expires_at, requested_by, action, params, reason, "
            "evidence, preview, risk, approvals_needed, plan_hash, status) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?, 'pending')",
            (now.isoformat(" "), (now + APPROVAL_TTL).isoformat(" "), requested_by, action, canonical(params),
             reason, canonical({"evidence": plan.evidence, "pin": plan.pin}), plan.preview, a.risk,
             a.approvals_needed, h))
        rid = cur.lastrowid
        self.notify(f"Change request {rid} ({action}, {a.risk} risk) needs {a.approvals_needed} approval(s): "
                    f"{plan.preview.splitlines()[0]}")
        return self.get(rid)

    def get(self, rid: int) -> dict:
        self.expire_stale()
        row = self.q.execute(
            "SELECT id, status, action, params, reason, evidence, preview, risk, approvals_needed, "
            "plan_hash, requested_by, created_at, expires_at, result FROM change_requests WHERE id = ?",
            (rid,)).fetchone()
        if not row:
            raise Refused(f"no change request {rid}")
        keys = ["id", "status", "action", "params", "reason", "evidence", "preview", "risk",
                "approvals_needed", "plan_hash", "requested_by", "created_at", "expires_at", "result"]
        out = dict(zip(keys, row))
        out["params"], out["evidence"] = json.loads(out["params"]), json.loads(out["evidence"])["evidence"]
        out["approved_by"] = [r[0] for r in self.q.execute(
            "SELECT approver FROM decisions WHERE request_id = ? AND decision = 'approve' ORDER BY decided_at",
            (rid,))]
        return out

    # -- called by people --

    def decide(self, rid: int, approver: str, approve: bool, plan_hash: str, note: str = "") -> dict:
        req = self.get(rid)
        if req["status"] != "pending":
            raise Refused(f"request {rid} is {req['status']}, not pending")
        if approver.lower().startswith("agent") or approver == req["requested_by"]:
            raise Refused("the requester (or another agent) cannot decide on a request")
        if plan_hash != req["plan_hash"]:
            raise Refused("the plan hash does not match: show the request again and approve what you read")
        self.q.execute("BEGIN IMMEDIATE")
        try:
            self.q.execute("INSERT INTO decisions VALUES (?,?,?,?,?,?)",
                           (rid, approver, "approve" if approve else "reject", plan_hash, note,
                            self.clock().isoformat(" ")))
            n = self.q.execute("SELECT count(*) FROM decisions WHERE request_id = ? AND decision = 'approve'",
                               (rid,)).fetchone()[0]
            new = "rejected" if not approve else ("approved" if n >= req["approvals_needed"] else "pending")
            self.q.execute("UPDATE change_requests SET status = ? WHERE id = ?", (new, rid))
            self.q.execute("COMMIT")
        except sqlite3.IntegrityError:
            self.q.execute("ROLLBACK")
            raise Refused(f"{approver} already decided on request {rid}") from None
        log.info("decision request=%s approver=%s approve=%s note=%r", rid, approver, approve, note)
        return self.get(rid)

    def expire_stale(self) -> None:
        self.q.execute("UPDATE change_requests SET status = 'expired' WHERE status IN ('pending', 'approved') "
                       "AND expires_at < ?", (self.clock().isoformat(" "),))

    # -- called by the executor, never by the agent --

    def execute(self, rid: int) -> dict:
        self.expire_stale()
        # Claim the request atomically, so two executors can never both run it.
        claimed = self.q.execute("UPDATE change_requests SET status = 'executing' "
                                 "WHERE id = ? AND status = 'approved'", (rid,)).rowcount
        if claimed != 1:
            raise Refused(f"request {rid} is not approved (status {self.get(rid)['status']})")
        req = self.get(rid)
        a = ACTIONS[req["action"]]
        status, result = "failed", ""
        writer = sqlite3.connect(self.fleet_path, isolation_level=None)
        try:
            writer.execute("BEGIN IMMEDIATE")                # lock, then re-check, then write
            try:
                plan = a.plan(writer, req["params"], self.clock())
                if self._plan_hash(req["action"], req["params"], plan) != req["plan_hash"]:
                    raise Refused("the data changed since approval; propose the change again")
                result = a.execute(writer, req["params"], plan)
                writer.execute("COMMIT")
                status = "executed"
            except Exception as e:
                writer.execute("ROLLBACK")
                result = f"{type(e).__name__}: {e}"
        finally:
            writer.close()
        self.q.execute("UPDATE change_requests SET status = ?, result = ?, finished_at = ? WHERE id = ?",
                       (status, result, self.clock().isoformat(" "), rid))
        log.info("execute request=%s status=%s result=%s", rid, status, result)
        self.notify(f"Change request {rid}: {status}. {result}")
        return self.get(rid)

    def pending(self) -> list[dict]:
        self.expire_stale()
        return [self.get(r[0]) for r in self.q.execute(
            "SELECT id FROM change_requests WHERE status IN ('pending', 'approved') ORDER BY id")]

    # -- the agent's tools --

    def tools(self, requested_by: str = "agent:ops") -> list[Tool]:
        tools = []
        for a in ACTIONS.values():
            def propose(reason: str, _a=a, **params) -> dict:
                try:
                    req = self.propose(_a.name, params, reason, requested_by)
                except Refused as e:
                    raise ToolError(str(e)) from None
                return {"request_id": req["id"], "status": req["status"],
                        "approvals_needed": req["approvals_needed"], "preview": req["preview"],
                        "note": "Nothing has changed yet. A person must approve this request; "
                                "tell the user its id."}
            props = dict(a.params_schema, reason={"type": "string",
                         "description": "Why this change is needed, citing the evidence you found."})
            tools.append(Tool(f"propose_{a.name}",
                              f"Propose a change for human approval (does not run it). {a.description}",
                              {"type": "object", "properties": props, "required": sorted(props),
                               "additionalProperties": False}, propose))

        def change_status(request_id: int) -> dict:
            try:
                req = self.get(request_id)
            except Refused as e:
                raise ToolError(str(e)) from None
            return {k: req[k] for k in ("id", "status", "action", "approved_by", "result")}

        tools.append(Tool("get_change_status", "Check the status of a change request you proposed.",
                          {"type": "object", "properties": {"request_id": {"type": "integer"}},
                           "required": ["request_id"], "additionalProperties": False}, change_status))
        return tools


# ---------- command line for the people who approve ----------

def main() -> None:
    from demo_data import TODAY, build_sqlite
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s", stream=sys.stderr)
    p = argparse.ArgumentParser(description="Review and approve agent change requests.")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("list")
    for name in ("show", "execute"):
        sub.add_parser(name).add_argument("id", type=int)
    for name in ("approve", "reject"):
        s = sub.add_parser(name)
        s.add_argument("id", type=int)
        s.add_argument("--as", dest="who", required=True)
        s.add_argument("--hash", help="the plan hash shown by 'show' (required to approve)")
        s.add_argument("--note", default="")
    args = p.parse_args()

    fleet = os.environ.get("OPS_DB")
    clock = utcnow
    if not fleet:                                       # demo data is frozen at 2026-12-14
        fleet, clock = "ops_demo.db", (lambda: TODAY)
        if not os.path.exists(fleet):
            build_sqlite(fleet)
    q = ApprovalQueue(os.environ.get("APPROVALS_DB", "approvals.db"), fleet, clock=clock)
    try:
        if args.cmd == "list":
            for r in q.pending():
                print(f"{r['id']:>4}  {r['status']:<9} {r['risk']:<4} {r['action']:<22} "
                      f"{len(r['approved_by'])}/{r['approvals_needed']}  {r['preview'].splitlines()[0]}")
        elif args.cmd == "show":
            print(json.dumps(q.get(args.id), indent=2, default=str))
        elif args.cmd in ("approve", "reject"):
            req = q.get(args.id)
            print(json.dumps(q.decide(args.id, args.who, args.cmd == "approve",
                                      args.hash or (req["plan_hash"] if args.cmd == "reject" else ""),
                                      args.note), indent=2, default=str))
        elif args.cmd == "execute":
            print(json.dumps(q.execute(args.id), indent=2, default=str))
    except Refused as e:
        sys.exit(f"refused: {e}")


if __name__ == "__main__":
    main()
