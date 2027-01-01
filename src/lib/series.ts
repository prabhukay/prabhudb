// Article series. Each part is either a published post (by its slug) or a planned title.
// Published parts take their title from the post; planned parts show as "coming next".

export interface SeriesPart {
	slug?: string; // file name in src/content/blog without the extension
	planned?: string; // title of a part that is not written yet
	blurb?: string;
}

export interface Series {
	id: string; // URL: /series/<id>/
	title: string;
	description: string;
	repo?: string; // where the runnable code lives
	parts: SeriesPart[];
}

export const SERIES: Series[] = [
	{
		id: 'python-db-agents',
		title: 'Python for database AI agents',
		description:
			'A hands-on series: build AI agents in Python that work with SQL databases and MongoDB, with guardrails enforced in code and in the database, not in the prompt. Every part has runnable code and tests.',
		repo: 'https://github.com/prabhukay/prabhudb/tree/main/examples/python-db-agents',
		parts: [
			{ slug: 'python-sql-agent-tool-calling', blurb: 'Tool calling, a read-only connection and a SQL guard, on SQLite.' },
			{ slug: 'python-mongodb-agent-pymongo', blurb: 'Safe aggregation pipelines, hidden fields and time limits with PyMongo.' },
			{ slug: 'mongodb-vector-search-runbook-agent', blurb: 'Retrieval over runbooks with MongoDB Vector Search and Voyage embeddings.' },
			{ slug: 'python-mcp-server-database', blurb: 'One read-only MCP server that any agent can use: Claude Code, Claude Desktop, your own.' },
			{ slug: 'database-agent-approval-queue', blurb: 'Guarded actions wait for a person, with the evidence attached.' },
			{ slug: 'testing-database-agents-golden-questions', blurb: 'Catch regressions in tools, guards and answers without paying for every run.' },
			{ slug: 'pgvector-runbook-agent-postgresql', blurb: 'A side-by-side with Part 3 so you can choose on evidence.' },
			{ slug: 'async-database-agents-at-scale', blurb: 'What changes when fifty agents share one database.' },
		],
	},
	{
		id: 'oracle-goldengate',
		title: 'Oracle GoldenGate, from migration to active-active',
		description:
			'A ten-part series on Oracle GoldenGate 26ai Microservices Architecture: how it works, preparing the database, a first replication, gap-free initial loads, zero-downtime migration, choosing a Replicat, lag monitoring, troubleshooting, DDL and active-active conflict handling. Independent notes based on Oracle\'s public documentation, not official Oracle material.',
		parts: [
			{ slug: 'goldengate-how-it-works', blurb: 'Extract, trails, distribution paths, Replicat, checkpoints and CSNs.' },
			{ slug: 'goldengate-prepare-oracle-database', blurb: 'Archive logging, force logging, users, roles and supplemental logging.' },
			{ slug: 'goldengate-first-replication', blurb: 'One table, end to end, with the Admin Client.' },
			{ slug: 'goldengate-initial-load-instantiation', blurb: 'Instantiation CSNs and Data Pump: no gaps, no duplicates.' },
			{ slug: 'goldengate-zero-downtime-migration', blurb: 'A cutover runbook with reverse replication as the way back.' },
			{ slug: 'goldengate-choosing-replicat', blurb: 'Classic, coordinated, integrated or parallel, and the tuning knobs.' },
			{ slug: 'goldengate-lag-heartbeat-monitoring', blurb: 'Heartbeat tables and GG_LAG for lag you can trust.' },
			{ slug: 'goldengate-troubleshooting-replicat-errors', blurb: 'ORA-01403, ORA-00001, REPERROR, exceptions tables and Logdump.' },
			{ slug: 'goldengate-ddl-replication', blurb: 'What DDL to replicate, what to keep out, and how to filter it.' },
			{ slug: 'goldengate-active-active-conflicts', blurb: 'Loop prevention with tags and automatic conflict resolution.' },
		],
	},
	{
		id: 'goldengate-migrations',
		title: 'Database migrations with Oracle GoldenGate',
		description:
			'A five-part series on moving a live database with Oracle GoldenGate 26ai: on premises to the cloud, one cloud to another, SQL Server to Oracle, Oracle to MySQL and Oracle to PostgreSQL. Each part is a self-contained guide with setup, a gap-free initial load, caveats, use cases and a way back. Builds on the Oracle GoldenGate series. Independent notes based on Oracle\'s public documentation, not official Oracle material.',
		parts: [
			{ slug: 'goldengate-migrate-onprem-to-cloud', blurb: 'On-premises Oracle to Autonomous AI Database, with OCI GoldenGate doing the apply.' },
			{ slug: 'goldengate-migrate-cloud-to-cloud', blurb: 'Amazon RDS for Oracle to OCI: rdsadmin procedures, a capture hub and no dump files.' },
			{ slug: 'goldengate-migrate-sqlserver-to-oracle', blurb: 'CDC capture, the purge task and an initial load from a snapshot LSN.' },
			{ slug: 'goldengate-migrate-oracle-to-mysql', blurb: 'Types, InnoDB and utf8mb4, no BATCHSQL, and binary logs for the way back.' },
			{ slug: 'goldengate-migrate-oracle-to-postgresql', blurb: 'Names, types, no poolers, and logical decoding for the way back.' },
		],
	},
	{
		id: 'oracle-performance',
		title: 'Oracle Database performance, from first look to materialized views',
		description:
			'An eight-part series for working DBAs: a tuning method built on DB time, triage of a slow database, Active Session History, reading the AWR report, optimizer statistics, indexing, histograms and materialized views. Each part has the SQL to run. Independent notes based on Oracle\'s public documentation for Oracle AI Database 26ai, not official Oracle material.',
		parts: [
			{ slug: 'oracle-tuning-101', blurb: 'DB time, CPU versus waits, wait classes and a top-down method.' },
			{ slug: 'oracle-performance-investigation', blurb: 'Host, active sessions, blockers, top SQL and plans with actual row counts.' },
			{ slug: 'oracle-ash-active-session-history', blurb: 'Samples as DB time, and ASH queries by SQL, plan line, object and blocker.' },
			{ slug: 'oracle-awr-report', blurb: 'Snapshot ranges, a reading order, compare-periods reports and plan changes.' },
			{ slug: 'oracle-optimizer-statistics', blurb: 'What the automatic job does, what to gather by hand, and how to roll back.' },
			{ slug: 'oracle-indexing-strategy', blurb: 'What an index costs, which columns deserve one, and invisible indexes for testing.' },
			{ slug: 'oracle-histograms', blurb: 'Skew, the four histogram types, SIZE AUTO and bind variables.' },
			{ slug: 'oracle-materialized-views', blurb: 'Fast refresh, query rewrite and real-time materialized views.' },
		],
	},
	{
		id: 'postgres-performance',
		title: 'PostgreSQL performance, from first look to schema design',
		description:
			"An eight-part series for developers and DBAs: a tuning method built on pg_stat_statements and wait events, reading EXPLAIN ANALYZE, planner statistics, when to index and when not to, VACUUM and autovacuum, schema design, the server settings that matter, and a closing checklist of dos and don'ts. Each part has SQL you can run, written for PostgreSQL 19 with notes for older releases.",
		parts: [
			{ slug: 'postgres-tuning-101', blurb: 'Running or waiting, pg_stat_statements, a top-down method and triage queries.' },
			{ slug: 'postgres-sql-tuning-explain', blurb: 'Reading EXPLAIN ANALYZE, estimated versus actual rows, and the rewrites that fix plans.' },
			{ slug: 'postgres-planner-statistics', blurb: 'pg_stats, ANALYZE, statistics targets and extended statistics for correlated columns.' },
			{ slug: 'postgres-when-to-index', blurb: 'What an index costs, when it helps, partial, expression and covering indexes.' },
			{ slug: 'postgres-vacuum-autovacuum', blurb: 'Dead rows, autovacuum thresholds, HOT updates, the xmin horizon and wraparound.' },
			{ slug: 'postgres-design-for-performance', blurb: 'Types, keys, constraints, TOAST and when partitioning helps or hurts.' },
			{ slug: 'postgres-memory-checkpoints-connections', blurb: 'Memory, checkpoints, connection pooling, timeouts and logging.' },
			{ slug: 'postgres-dos-and-donts', blurb: 'The whole series as a checklist, and the first hour on a slow server.' },
		],
	},
	{
		id: 'amazon-emr',
		title: 'Amazon EMR, from first cluster to production',
		description:
			'An eight-part series for DBAs and data engineers on Amazon EMR: how EMR works and its two release trains (emr-7.x and the Spark-only emr-spark-8.x), a first cluster on EC2, EMR Serverless, pulling Oracle, PostgreSQL and MySQL tables into S3 with Spark JDBC, Iceberg tables kept current with MERGE INTO, Spark tuning, cost control with Spot and managed scaling, and troubleshooting. Each part has the commands and code to run, written for emr-spark-8.2.0 with notes for emr-7.x.',
		parts: [
			{ slug: 'emr-how-it-works', blurb: 'EC2, Serverless or EKS, the 7.x and 8.x release trains, nodes, S3 and billing.' },
			{ slug: 'emr-first-cluster-ec2', blurb: 'Default roles, create-cluster, a PySpark step, its logs and auto-termination.' },
			{ slug: 'emr-serverless-spark-jobs', blurb: 'Applications, job runs, runtime roles, capacity limits and scaling profiles.' },
			{ slug: 'emr-spark-jdbc-database-extract', blurb: 'Partitioned JDBC reads, what the source database sees, and a consistent SCN cut.' },
			{ slug: 'emr-iceberg-cdc-merge', blurb: 'Glue catalog tables, MERGE INTO for change data, time travel and maintenance.' },
			{ slug: 'emr-spark-performance-tuning', blurb: 'The Spark UI, executor memory, AQE, broadcast joins, file layout and committers.' },
			{ slug: 'emr-cost-scaling-spot', blurb: 'Idle clusters, instance fleets, Spot, managed scaling, Graviton and Serverless limits.' },
			{ slug: 'emr-troubleshooting', blurb: 'Failed steps, logs, YARN memory kills, S3 503s and the alarms to set.' },
		],
	},
	{
		id: 'production-db-troubleshooting',
		title: 'Production DB troubleshooting: Oracle',
		description:
			'A ten-part runbook series for the incidents that take production Oracle databases down: a hung single instance, one hung RAC instance, a whole RAC database hung, lock chains and deadlocks, a stuck archiver, memory errors, ORA-01555 and ORA-01652, runaway CPU, running out of sessions, and ORA-00600. Each part starts from the symptom and gives the commands to find the cause and the safest way out.',
		parts: [
			{ slug: 'oracle-database-hang-hanganalyze', blurb: 'Preliminary connections, HANGANALYZE, wait chains and the final blocker.' },
			{ slug: 'oracle-rac-instance-hang', blurb: 'GV$ views, LMS, Blocker Resolver, eviction and draining one instance.' },
			{ slug: 'oracle-rac-database-hang', blurb: 'Every instance stuck at once: recovery area, ASM, interconnect or a global lock.' },
			{ slug: 'oracle-lock-contention-deadlocks', blurb: 'TX and TM enqueues, the locked row, unindexed foreign keys and ORA-00060.' },
			{ slug: 'oracle-archiver-stuck-recovery-area-full', blurb: 'ORA-00257, freeing space with RMAN, restore points and standby lag.' },
			{ slug: 'oracle-ora-04031-04036-memory-errors', blurb: 'Shared pool exhaustion, literal SQL and sessions past the PGA limit.' },
			{ slug: 'oracle-ora-01555-ora-01652-undo-temp', blurb: 'Snapshot too old with V$UNDOSTAT, and who is filling TEMP.' },
			{ slug: 'oracle-runaway-session-high-cpu', blurb: 'From an OS process ID to the SQL, the plan change and CANCEL SQL.' },
			{ slug: 'oracle-sessions-processes-exhausted', blurb: 'ORA-00020, connection storms, pool sizing and listener rate limits.' },
			{ slug: 'oracle-ora-00600-incidents-adrci', blurb: 'Impact first, then ADRCI, corruption checks and a package for Support.' },
		],
	},
	{
		id: 'mysql-hands-on',
		title: 'MySQL for DBAs: InnoDB internals to replication',
		description:
			'A five-part hands-on series for MySQL 8.4: how InnoDB stores and changes rows, finding slow queries with statement digests and EXPLAIN ANALYZE, indexing InnoDB tables, locks and deadlocks, and GTID replication. Every example was run on a real MySQL server, with the output shown.',
		parts: [
			{ slug: 'mysql-innodb-how-it-works', blurb: 'Clustered index, buffer pool, redo, undo, MVCC and the doublewrite buffer.' },
			{ slug: 'mysql-explain-analyze-query-tuning', blurb: 'Statement digests, the sys schema, the slow log and EXPLAIN ANALYZE.' },
			{ slug: 'mysql-indexing-innodb', blurb: 'Covering indexes, column order, invisible indexes, histograms and online DDL.' },
			{ slug: 'mysql-locking-deadlocks', blurb: 'Record, gap and next-key locks, metadata locks and the deadlock report.' },
			{ slug: 'mysql-replication-gtid', blurb: 'GTID setup, replica monitoring, lag, parallel apply and safe recovery.' },
		],
	},
	{
		id: 'dynamodb-hands-on',
		title: 'Amazon DynamoDB for database engineers',
		description:
			'A five-part series for relational DBAs and developers: keys and access patterns, secondary indexes and single-table design, capacity and hot partitions, conditional writes and transactions, and Streams, TTL, backups and global tables. Every Python example runs with boto3.',
		parts: [
			{ slug: 'dynamodb-data-modeling-keys', blurb: 'Partition and sort keys, item collections, Query versus Scan, access patterns first.' },
			{ slug: 'dynamodb-single-table-design-gsi', blurb: 'GSIs, LSIs, projections, sparse and overloaded indexes.' },
			{ slug: 'dynamodb-capacity-throttling-hot-partitions', blurb: 'Capacity arithmetic, throttling, retries and finding hot keys.' },
			{ slug: 'dynamodb-transactions-conditional-writes', blurb: 'Optimistic locking, atomic counters, transactions and idempotency tokens.' },
			{ slug: 'dynamodb-streams-ttl-backup', blurb: 'Change data with Streams, TTL expiry, point-in-time recovery and global tables.' },
		],
	},
	{
		id: 'redshift-hands-on',
		title: 'Amazon Redshift for DBAs',
		description:
			'A five-part series for OLTP DBAs running a Redshift warehouse on RA3 or Serverless: the architecture and what differs from PostgreSQL, distribution and sort keys, loading with COPY and MERGE, query tuning and workload management, and routine maintenance. Each part has the SQL to run.',
		parts: [
			{ slug: 'redshift-architecture-for-dbas', blurb: 'Leader and compute nodes, slices, columnar blocks, zone maps and encodings.' },
			{ slug: 'redshift-distribution-sort-keys', blurb: 'Distribution styles, join-friendly keys, skew and sort keys.' },
			{ slug: 'redshift-loading-copy-unload', blurb: 'COPY from S3, load errors, staging tables with MERGE, and UNLOAD to Parquet.' },
			{ slug: 'redshift-query-tuning-explain', blurb: 'Redistribution steps in EXPLAIN, SYS views, WLM and concurrency scaling.' },
			{ slug: 'redshift-maintenance-vacuum-analyze-mvs', blurb: 'VACUUM, ANALYZE, materialized views, snapshots and a weekly health check.' },
		],
	},
	{
		id: 'cockroachdb-hands-on',
		title: 'CockroachDB for DBAs: distributed SQL in practice',
		description:
			'A five-part series for PostgreSQL and Oracle DBAs: how ranges, Raft and leaseholders store your data, primary keys that avoid hotspots, transactions and the 40001 retry loop, multi-region tables and survival goals, and troubleshooting performance with EXPLAIN ANALYZE and contention data.',
		parts: [
			{ slug: 'cockroachdb-architecture-ranges-raft', blurb: 'Layers, ranges, replicas, Raft, leaseholders and what a node failure does.' },
			{ slug: 'cockroachdb-schema-primary-keys-hotspots', blurb: 'Sequential keys, UUIDs, hash-sharded indexes and STORING columns.' },
			{ slug: 'cockroachdb-transactions-retries', blurb: 'SERIALIZABLE and READ COMMITTED, retry errors and a working retry loop.' },
			{ slug: 'cockroachdb-multi-region', blurb: 'Regions, survival goals, and REGIONAL BY TABLE, REGIONAL BY ROW and GLOBAL tables.' },
			{ slug: 'cockroachdb-performance-troubleshooting', blurb: 'EXPLAIN ANALYZE, statement statistics, contention events and index recommendations.' },
		],
	},
];

export function seriesFor(slug: string): { series: Series; index: number } | undefined {
	for (const series of SERIES) {
		const index = series.parts.findIndex((p) => p.slug === slug);
		if (index >= 0) return { series, index };
	}
	return undefined;
}
