---
title: 'Active-active GoldenGate: loop prevention and conflict resolution'
description: 'Part 10 of Oracle GoldenGate, from migration to active-active. Two databases that both accept writes: how to stop changes bouncing back and forth, how to design most conflicts away, and how automatic conflict detection and resolution decides the rest.'
pubDate: 2026-12-16
tags: ['goldengate', 'replication', 'cloud']
---

Everything so far has been one-way. Active-active replication runs flows in both directions between databases that both accept writes: two regions serving local users, or an old and a new system running side by side during a long migration. It brings two problems one-way replication never has:

1. **Loops.** A change made on site A is applied on site B by Replicat. Site B's Extract sees that change in its redo and sends it back to A, and so on forever.
2. **Conflicts.** Two sites change the same row at nearly the same time, or one updates a row the other just deleted. Each site applies the other's change, and without rules they end up different.

The first problem has a clean mechanical fix. The second needs design first and configuration second.

## Two sites, four processes

```text
 site A (pdbeast)                                  site B (pdbwest)
  Extract exta ──► path ──────────────────────────► Replicat repb
  Replicat repa ◄─────────────────────────── path ◄── Extract extb
```

Each site runs an Extract for its own changes and a Replicat for the other site's changes. Each half is configured exactly like Parts 2 to 4, including a careful instantiation. The new part is telling each Extract to ignore what its local Replicat applied.

## Loop prevention with tags

On Oracle, Replicat's changes can be tagged in the redo, and Extract can be told to skip tagged changes.

On the Replicat side, `DBOPTIONS SETTAG` sets the tag. The documented default is `00`, so Replicat's transactions are tagged even if you do not set it:

```text
-- site B, applying site A's changes
REPLICAT repb
USERIDALIAS ggwest DOMAIN OracleGoldenGate
DBOPTIONS SETTAG 01
SOURCECATALOG pdbeast
MAP hr.*, TARGET hr.*;
```

On the Extract side, `TRANLOGOPTIONS EXCLUDETAG` tells the logmining server to leave tagged redo out:

```text
-- site B's own Extract
EXTRACT extb
USERIDALIAS ggwest DOMAIN OracleGoldenGate
EXTTRAIL eb
TRANLOGOPTIONS EXCLUDETAG 01
TABLE hr.*;
```

Using a distinct tag per incoming flow (01 for changes from A, 02 for changes from C, and so on) costs nothing and tells you later where a change came from. With three or more sites, each Extract excludes the tags of every Replicat on its site. An alternative documented for Oracle sources is `TRANLOGOPTIONS EXCLUDEUSER` with the Replicat's database user, but tags are more precise.

Test loop prevention before you go live: make one change on A, and check that it arrives on B and that B's Extract statistics do not count it.

## Design conflicts away first

Conflict resolution is a safety net, not a design. Each conflict means some user's change was overwritten or merged, and that is a business decision as much as a technical one. Most active-active systems that work well avoid most conflicts by construction:

- **Partition ownership.** Each row has one home site that writes it: customers by region, accounts by branch. The other site reads it and may write it only in a failover.
- **Unique keys that cannot collide.** Two sites using the same sequence will generate the same primary key. Use non-overlapping ranges per site, an interleaved scheme (one site odd, the other even), a site prefix, or globally unique identifiers.
- **Inserts, not updates, for counters and logs.** An append-only ledger of movements does not conflict; a single balance column updated everywhere does.
- **DDL at one site only** ([Part 9](/blog/goldengate-ddl-replication/)).
- **One writer for batch jobs.** Run each batch at one site.

## Kinds of conflict

| Conflict | Example | What a rule must decide |
|---|---|---|
| Insert-insert | Both sites insert the same key | Which row survives |
| Update-update | Both sites update the same row | Which values win, per row or per group of columns |
| Update-delete | One site updates a row the other deleted | Whether the update brings the row back |
| Delete of a missing row | A row is deleted on both sites | Usually nothing; it is already gone |

## Automatic conflict detection and resolution

For Oracle databases, GoldenGate's automatic conflict detection and resolution (ACDR) is configured in the database with `DBMS_GOLDENGATE_ADM`, on every database that replicates the table, and applied by the inbound server. That means it needs **integrated Replicat or parallel Replicat in integrated mode** ([Part 6](/blog/goldengate-choosing-replicat/)).

### Latest timestamp wins

```sql
BEGIN
  DBMS_GOLDENGATE_ADM.ADD_AUTO_CDR(
    schema_name => 'HR',
    table_name  => 'EMPLOYEES');
END;
/
```

This adds an invisible timestamp column (`CDRTS$ROW`) that records when each row last changed, and sets up supplemental logging for the columns. When an incoming change conflicts, the row with the later timestamp wins. Because the comparison is on time, keep the clocks on all sites synchronized.

### Column groups: different sites, different columns

Often the "conflict" is not real: one site changed the phone number while the other changed the salary. Column groups give each set of columns its own timestamp, so changes to different groups both survive:

```sql
BEGIN
  DBMS_GOLDENGATE_ADM.ADD_AUTO_CDR_COLUMN_GROUP(
    schema_name       => 'HR',
    table_name        => 'EMPLOYEES',
    column_list       => 'SALARY, COMMISSION_PCT',
    column_group_name => 'COMPENSATION_CG');
END;
/
```

### Delta resolution for amounts

For balances and quantities, neither change should simply win. If one site adds 750 and the other subtracts 50, the right result applies both. Delta resolution adds the difference between the incoming new and old values to the current value:

```sql
BEGIN
  DBMS_GOLDENGATE_ADM.ADD_AUTO_CDR(schema_name => 'OE', table_name => 'ORDERS');
  DBMS_GOLDENGATE_ADM.ADD_AUTO_CDR_DELTA_RES(
    schema_name => 'OE',
    table_name  => 'ORDERS',
    column_name => 'ORDER_TOTAL');
END;
/
```

The documentation's example: a balance of 1000 becomes 1750 on one site and 950 on the other, and both sites converge on 1700.

### Deletes and tombstones

A late update for a row that was already deleted elsewhere is the hardest case: should it bring the row back? Turning on tombstones records deleted rows with their delete time, so a later-arriving change can be compared against the delete:

```sql
BEGIN
  DBMS_GOLDENGATE_ADM.ALTER_AUTO_CDR(
    schema_name       => 'HR',
    table_name        => 'EMPLOYEES',
    tombstone_deletes => TRUE);
END;
/
```

Purge old tombstones on a schedule with `DBMS_GOLDENGATE_ADM.PURGE_TOMBSTONES`.

### Other policies

The documentation also describes earliest timestamp, delete-always-wins and site priority (`ACDR SITE_PRIORITY` in the Replicat parameter file, before the `MAP` statements), which use an extra hidden version column. Use them when the business rule really is "this site always wins", for example a head office over branches.

### Restrictions worth knowing

- Leave `LOGALLSUPCOLS` at its default.
- ACDR cannot be combined with `REPERROR` or `MAPEXCEPTION` on the same table, so plan your exception handling ([Part 8](/blog/goldengate-troubleshooting-replicat-errors/)) per table.
- Configure ACDR the same way on every database that replicates the table, as the documentation describes.

For non-Oracle databases, conflict detection and resolution is configured manually in the Replicat parameter file instead.

## Run it like a production system

- **Measure lag in both directions** with heartbeat tables ([Part 7](/blog/goldengate-lag-heartbeat-monitoring/)). Every second of lag is a window for conflicts.
- **Watch conflict counts.** A sudden rise in resolved conflicts usually means a partitioning rule was broken, such as a batch job started at the wrong site.
- **Rehearse failover.** If site A goes down, B takes all writes. When A comes back, its Extract and Replicat catch up from their checkpoints, and conflicts from the overlap are resolved by your rules. Practise it before you depend on it.
- **Compare data on a schedule.** Conflict resolution keeps sites converging; a comparison proves they did.

## Series summary

1. [How GoldenGate works](/blog/goldengate-how-it-works/): Extract, trails, paths, Replicat, checkpoints and CSNs.
2. [Prepare the database](/blog/goldengate-prepare-oracle-database/): logging, users and supplemental logging.
3. [First replication](/blog/goldengate-first-replication/): the Admin Client, step by step.
4. [Initial load](/blog/goldengate-initial-load-instantiation/): instantiation CSNs, no gaps, no duplicates.
5. [Zero-downtime migration](/blog/goldengate-zero-downtime-migration/): cutover with a way back.
6. [Choosing a Replicat](/blog/goldengate-choosing-replicat/): parallel by default.
7. [Lag you can trust](/blog/goldengate-lag-heartbeat-monitoring/): heartbeat tables.
8. [Troubleshooting apply errors](/blog/goldengate-troubleshooting-replicat-errors/): Logdump and exceptions tables.
9. [DDL replication](/blog/goldengate-ddl-replication/): what to include and what to keep out.
10. Active-active: loops and conflicts, this part.

Sources: [Excluding Replicat transactions in bidirectional replication](https://docs.oracle.com/en/database/goldengate/core/26/coredoc/replicat-excluding-replicat-transactions-bidirectional-replication.html) · [Automatic conflict detection and resolution](https://docs.oracle.com/en/database/goldengate/core/26/coredoc/administer-automatic-cdr.html) · [DBMS_GOLDENGATE_ADM](https://docs.oracle.com/en/database/oracle/oracle-database/26/arpls/DBMS_GOLDENGATE_ADM.html)
