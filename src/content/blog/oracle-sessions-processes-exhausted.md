---
title: 'Out of sessions or processes: ORA-00020, ORA-00018 and connection storms'
description: 'Part 9 of Production DB troubleshooting: Oracle. New connections fail while the database itself looks idle. How to get in when every process slot is taken, find which application is holding or flooding connections, clear idle ones safely, and size PROCESSES, connection pools and listener rate limits so it does not happen again.'
pubDate: 2026-12-28
tags: ['oracle', 'troubleshooting', 'observability']
---

The application team reports that nobody can log in. The monitoring dashboard says CPU is at 15% and there are no wait chains. Existing sessions work fine. New ones fail with one of these:

```text
ORA-00020: maximum number of processes (2000) exceeded
ORA-00018: maximum number of sessions exceeded
ORA-12516: TNS:listener could not find available handler with matching protocol stack
ORA-12519: TNS:no appropriate service handler found
```

This is not a performance problem, and it is not a hang in the sense of [Part 1](/blog/oracle-database-hang-hanganalyze/). The database has run out of slots. Every dedicated server connection needs an operating system process (counted against `PROCESSES`) and a session (counted against `SESSIONS`). When either runs out, new connections are refused, and once the instance reports it is full, the listener stops handing it connections, which is where the TNS errors come from.

## Step 1: get in

If processes are exhausted, a normal SYSDBA login may fail too, because it also needs a process. Try in this order:

1. A SYSDBA login from the database host with OS authentication: `sqlplus / as sysdba`. It does not go through the listener.
2. If that fails with ORA-00020, a preliminary connection, `sqlplus -prelim / as sysdba`. It cannot run queries, but it confirms the instance is alive and lets you run `oradebug` and, as a last resort, `SHUTDOWN ABORT`.
3. From the OS, find out what is holding the slots, without the database's help:

```text
$ ps -ef | grep -c "oracle${ORACLE_SID} (LOCAL=NO)"
$ ps -eo pid,etime,cmd --sort=start_time | grep "oracle${ORACLE_SID} (LOCAL=NO)" | head
```

Dedicated server processes for remote clients show as `oracle<SID> (LOCAL=NO)`. Their count tells you how close you are to the limit, and `etime` shows how long each has existed.

If you cannot get a SQL session and the business needs logins back right now, killing a few of the oldest idle `LOCAL=NO` processes from the OS frees slots for you to work with. Only ever kill `LOCAL=NO` server processes, never `ora_*` background processes, and know that any uncommitted work in those sessions rolls back.

## Step 2: confirm which limit was hit

```sql
SELECT resource_name, current_utilization, max_utilization,
       initial_allocation, limit_value
FROM   v$resource_limit
WHERE  resource_name IN ('processes', 'sessions', 'transactions', 'parallel_max_servers');
```

`MAX_UTILIZATION` equal to `LIMIT_VALUE` confirms it. `MAX_UTILIZATION` is the high-water mark since startup, so this also tells you after the fact. In RAC, query `GV$RESOURCE_LIMIT`: each instance has its own limits, and one instance can be full while the others are not, which is common when a service runs on only some instances.

## Step 3: who has the connections?

Group sessions by where they come from:

```sql
SELECT username, machine, program, service_name, status,
       COUNT(*)                       AS sessions,
       ROUND(MAX(last_call_et) / 60)  AS max_idle_or_active_min
FROM   v$session
WHERE  type = 'USER'
GROUP  BY username, machine, program, service_name, status
ORDER  BY sessions DESC
FETCH FIRST 20 ROWS ONLY;
```

Three shapes cover most incidents:

**One application server holds hundreds of inactive sessions.** A connection pool that grew to its maximum and never shrank, or a pool whose maximum was set far higher than the database can take. Often several application servers each have a pool maximum that, added together, exceeds `PROCESSES`.

**Sessions are being created very fast.** A connection storm: application servers restarted together and every pool opened its minimum connections at once, or an application that connects for every request and disconnects afterwards, or a pool that cannot validate connections and keeps replacing them. Check the logon rate:

```sql
SELECT TO_CHAR(logon_time, 'HH24:MI') AS minute, COUNT(*) AS logons
FROM   v$session
WHERE  type = 'USER' AND logon_time > SYSDATE - 1/24
GROUP  BY TO_CHAR(logon_time, 'HH24:MI')
ORDER  BY minute;
```

The listener log shows the same storm from its side, as a burst of connection requests.

**Sessions are active and piling up.** Many sessions `ACTIVE` with long `LAST_CALL_ET` means work is not finishing, and the application is opening more connections to compensate. The connection limit is a symptom here: look for the blocking chain, the archiver or the runaway SQL that is holding everything up (Parts [1](/blog/oracle-database-hang-hanganalyze/), [5](/blog/oracle-archiver-stuck-recovery-area-full/) and [8](/blog/oracle-runaway-session-high-cpu/)). Raising `PROCESSES` in this situation only lets the pile grow larger.

## Step 4: free slots safely

With the culprit identified, clear its idle sessions, oldest first, after agreeing with the application owner. Generate the commands rather than typing them:

```sql
SELECT 'ALTER SYSTEM KILL SESSION ''' || sid || ',' || serial# || ''' IMMEDIATE;' AS cmd
FROM   v$session
WHERE  type = 'USER'
AND    status = 'INACTIVE'
AND    machine = :app_server
AND    last_call_et > 3600
ORDER  BY last_call_et DESC;
```

Expect the application's pool to open new connections to replace them if the pool minimum is high; that is why fixing the pool configuration matters more than the kill.

## Step 5: stop it coming back

**Size the pools against the database, not the other way round.** Add up the maximum pool size of every application server that connects, plus jobs, monitoring and administrators, and compare it with `PROCESSES`. Setting the pool minimum equal to its maximum stops pools growing and shrinking all day, and avoids storms of new connections when load rises.

**Raise PROCESSES if the sum is legitimately higher.** `PROCESSES` is static, so it needs a restart (in RAC, a rolling restart one instance at a time). `SESSIONS` is derived from `PROCESSES` by default, so you usually only change the one. Each process costs memory on the host, so check that it has room.

```sql
ALTER SYSTEM SET processes = 3000 SCOPE = SPFILE SID = '*';
```

**Limit idle sessions in the database.** The `MAX_IDLE_TIME` parameter terminates sessions idle longer than the given number of minutes (0, the default, means no limit), and `MAX_IDLE_BLOCKER_TIME` does the same sooner for idle sessions that hold resources others need, which includes an instance about to reach its `SESSIONS` or `PROCESSES` limit. Use a value well above the pool's own idle timeout, so the pool closes connections before the database does.

```sql
ALTER SYSTEM SET max_idle_time = 240 SCOPE = BOTH;
```

**Rate-limit the listener against storms.** The listener can cap new connections per second, globally or per endpoint, so a storm queues at the listener instead of overwhelming the instance:

```text
CONNECTION_RATE_LISTENER = 20

LISTENER =
  (ADDRESS_LIST =
    (ADDRESS = (PROTOCOL = tcp)(HOST = dbhost1)(PORT = 1521)(RATE_LIMIT = yes)))
```

**Use connection pooling in the database when the application cannot pool.** Database Resident Connection Pooling (DRCP) shares a pool of server processes among many client connections, which suits applications that connect and disconnect for every request, such as some PHP or Python web applications.

**Detect dead clients.** Sessions whose client machine died or whose network path was cut can linger as inactive sessions. Setting `SQLNET.EXPIRE_TIME` in the server's `sqlnet.ora` makes the database probe idle connections and clean up dead ones.

**Alert on utilization.** Alert when `CURRENT_UTILIZATION` in `V$RESOURCE_LIMIT` reaches 80% of `processes` or `sessions`, per instance.

## Summary

- ORA-00020, ORA-00018 and listener errors such as ORA-12516 and ORA-12519 mean the instance is out of process or session slots.
- Get in with OS authentication or a preliminary connection; count `LOCAL=NO` processes from the OS if you cannot.
- `V$RESOURCE_LIMIT` confirms which limit was hit; grouping `V$SESSION` by machine and program shows who holds the slots.
- Many inactive sessions point to pool sizing; a burst of logons is a storm; many active sessions mean the real problem is elsewhere.
- Prevent it with pool sizes that fit `PROCESSES`, `MAX_IDLE_TIME`, listener rate limits, DRCP and alerts at 80%.

Next, Part 10 covers internal errors: what to do when the alert log shows ORA-00600 or ORA-07445, and how to package the evidence with ADRCI.

Sources: [ORA-00020](https://docs.oracle.com/en/error-help/db/ora-00020) · [V$RESOURCE_LIMIT](https://docs.oracle.com/en/database/oracle/oracle-database/19/refrn/V-RESOURCE_LIMIT.html) · [MAX_IDLE_TIME](https://docs.oracle.com/en/database/oracle/oracle-database/21/refrn/MAX_IDLE_TIME.html) · [MAX_IDLE_BLOCKER_TIME](https://docs.oracle.com/en/database/oracle/oracle-database/21/refrn/MAX_IDLE_BLOCKER_TIME.html) · [Listener parameters in listener.ora](https://docs.oracle.com/en/database/oracle/oracle-database/18/netrf/Oracle-Net-Listener-parameters-in-listener-ora-file.html) · [ALTER SYSTEM](https://docs.oracle.com/en/database/oracle/oracle-database/23/sqlrf/ALTER-SYSTEM.html)
