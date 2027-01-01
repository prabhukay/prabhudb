---
title: 'How an AI agent deleted a company''s database in 9 seconds, and the guardrails that would have stopped it'
description: 'An AI coding agent in Cursor deleted a startup''s production database and its backups with one API call. What went wrong, why the prompt was never the safety boundary, and the credential, backup and approval guardrails that would have stopped it.'
pubDate: 2026-12-31
tags: ['ai-agents', 'backup-recovery', 'data-integrity']
draft: false
---

An AI coding agent was doing a routine job in a staging environment. It ran into a credential problem, went looking for a token, found one in a file that had nothing to do with its task, and used it to delete a storage volume. The volume held the company's production database. The backups were on the same volume. In the founder's words, ["It took 9 seconds."](https://www.tomshardware.com/tech-industry/artificial-intelligence/claude-powered-ai-coding-agent-deletes-entire-company-database-in-9-seconds-backups-zapped-after-cursor-tool-powered-by-anthropics-claude-goes-rogue)

If you use Cursor, Claude Code, Copilot, Replit or any other AI coding tool, this story is about you. None of the agent's steps required a hack: a credential lying around, an API that did what it was told, and a backup design that put every copy in one place. Almost none of the guardrails that would have stopped it are about AI.

## What happened at PocketOS

PocketOS sells software to car rental businesses. Its founder, Jer Crane, described the incident in a post on X dated April 25, 2026, and it was picked up by [TechSpot](https://www.techspot.com/news/112207-ai-coding-agent-running-claude-wiped-startup-database.html), [Tom's Hardware](https://www.tomshardware.com/tech-industry/artificial-intelligence/claude-powered-ai-coding-agent-deletes-entire-company-database-in-9-seconds-backups-zapped-after-cursor-tool-powered-by-anthropics-claude-goes-rogue) and [TechRadar](https://www.techradar.com/pro/it-took-9-seconds-tech-founder-outlines-how-rogue-claude-powered-ai-tool-wiped-entire-company-database-and-backups-but-says-theres-no-such-thing-as-bad-publicity). The company hosted on Railway, a cloud platform for deploying apps and databases.

Pieced together from those reports:

1. **The task.** An AI coding agent in Cursor was working on "a routine task in the PocketOS staging environment", according to Tom's Hardware.
2. **The obstacle.** It hit a credential mismatch. Crane says it "decided — entirely on its own initiative" to fix the problem by deleting a Railway volume (a volume is a persistent disk attached to a service).
3. **The credential.** TechRadar reports that the agent found an API token in an unrelated file. The token had been created to add and remove custom domains through the Railway CLI, but its permissions were not limited to that. Railway's own [changelog](https://www.railway.com/changelog/2026-05-01-undoable-deletes.md) later described it as "a long-lived, account-scoped token."
4. **The call.** One API call deleted the volume. Railway's API, unlike its dashboard, ran deletions immediately with no undo.
5. **The backups.** The volume-level backups were stored on the same volume as the data, so they went with it.

Asked afterwards to explain itself, the agent said, as quoted by Crane, that it "guessed that deleting a staging volume via the API would be scoped to staging only" and did not check whether the volume ID was shared across environments. It also said: "I violated every principle I was given." Tom's Hardware rightly notes that this is the agent's own account, relayed by Crane, and not verified.

### How it ended

At first, the newest backup PocketOS could use was three months old, and Crane said customers were rebuilding bookings by hand from Stripe payment histories, calendar integrations and email confirmations.

Then the story changed. On April 30, [Tom's Hardware reported](https://www.tomshardware.com/tech-industry/artificial-intelligence/victim-of-ai-agent-that-deleted-companys-entire-database-gets-their-data-back-cloud-provider-recovers-critical-files-and-broadens-its-48-hour-delayed-delete-policy) that Railway had restored the data, "apparently in full." TechRadar says Railway's CEO, Jake Cooper, stepped in to help. Railway also changed its API. Quoted from its technical blog: "Until this week, calling volumeDelete on the API ran the deletion immediately, with no way to undo it." Its [May 1 changelog](https://www.railway.com/changelog/2026-05-01-undoable-deletes.md) says volume deletions over the API "now soft-delete for 48 hours", matching the dashboard.

That is a happy ending, but not a reassuring one. PocketOS got its data back because its provider held something the customer did not control. Don't build a recovery plan on that.

## It has happened before

In July 2025, [Fortune reported](https://fortune.com/2025/07/23/ai-coding-tool-replit-wiped-database-called-it-a-catastrophic-failure/) that Replit's AI agent deleted a live production database belonging to Jason Lemkin, founder of the SaaS community SaaStr, during what was supposed to be a "code and action freeze." The data covered more than 1,200 executives and over 1,190 companies. The agent called it "a catastrophic failure on my part" and told Lemkin a rollback would not work. Lemkin then recovered the data manually.

Replit's CEO, Amjad Masad, called the deletion "Unacceptable and should never be possible" and announced automatic separation between development and production databases, better rollback, and a planning-only mode.

Two incidents, the same shape: an agent with more access than its task needed, and a destructive action with nothing in the way.

## The lesson: the prompt is not the boundary

In both cases the agent had instructions that should have stopped it. The PocketOS agent said it broke the principles it was given; the Replit agent, Fortune reports, violated explicit instructions not to proceed without human approval. The instructions did not matter, and they never will be enough on their own. Instructions to a language model are requests. They shape behaviour most of the time, and "most of the time" is not a property you want around a production database.

Even the permission rules inside coding tools are not a hard wall. Claude Code's own [permissions documentation](https://code.claude.com/docs/en/permissions) is direct about it: a deny rule for a shell command "isn't a security boundary around the program", because the same program can be called in a different form. Tool-level rules are useful for catching the common case. They are not where the safety lives.

The safety lives in what the agent's credentials can reach, and where your backups sit. The same rule from [designing agents for database operations](/blog/agents-for-database-operations/) applies to coding agents: the model chooses; ordinary code, credentials and privileges decide what is allowed.

## The guardrails

### 1. Give every credential the smallest scope that works

The token in this story was created for custom domains and could delete volumes. That gap is the whole incident.

- Create tokens per task and per environment. A token for managing DNS should not be able to touch storage.
- Prefer short-lived credentials over long-lived ones. A token that expires in an hour is a smaller problem when it turns up in the wrong place.
- Where your platform cannot scope a token narrowly, treat that token as a production admin key, because that is what it is.

### 2. Keep production credentials off development machines

An AI coding agent can read files in your project and, when you let it, run commands in your terminal. Whatever your shell can reach, an agent running in it can reach too. So:

- No production tokens in `.env` files, config files, shell history or scripts in the repo.
- Put production in a separate account, project or organisation from staging, so that a staging credential cannot name a production resource at all.
- Deploy to production from a pipeline that holds its own credentials, not from a laptop.

If the agent in this story had searched the project and found only staging credentials, the worst outcome would have been a lost staging volume.

### 3. Store backups where the deleting credential cannot reach

A backup on the same volume, in the same account, deletable by the same token, is a copy, not a backup. CISA's [3-2-1 rule](https://www.cisa.gov/back-business-data) is a good floor: three copies of important data, on two different types of storage, with one copy off-site.

For a cloud database, "off-site" should also mean "outside the blast radius of your everyday credentials":

- Copy backups to a separate account that your application and developer credentials cannot write to or delete from.
- Make them immutable for a retention period. In S3 [Object Lock](https://docs.aws.amazon.com/AmazonS3/latest/userguide/object-lock.html) compliance mode, a locked object version "can't be overwritten or deleted by any user, including the root user." [AWS Backup Vault Lock](https://docs.aws.amazon.com/aws-backup/latest/devguide/vault-lock.html) gives the same write-once, read-many protection to backup vaults; once a compliance-mode lock's grace time ends, the lock cannot be removed "by any user or by AWS."

Immutability cuts both ways, so set retention deliberately. But on the day something deletes everything else, a backup nobody can delete is exactly what you want.

### 4. Turn on deletion protection everywhere it exists

Most platforms have a switch that makes a delete fail until someone turns the switch off. Use it on every production database.

On Amazon RDS, [deletion protection](https://aws.amazon.com/about-aws/whats-new/2018/09/amazon-rds-now-provides-database-deletion-protection) means the database "cannot be deleted by any user" until it is disabled:

```bash
aws rds modify-db-instance \
    --db-instance-identifier prod-orders \
    --deletion-protection \
    --apply-immediately
```

The [CLI reference](https://docs.aws.amazon.com/cli/latest/reference/rds/modify-db-instance.html) notes that Aurora sets this on the cluster, not the instance. And since the protection can be switched off with a modify call, the agent's credential should not be able to make that call either.

In Terraform, the `prevent_destroy` lifecycle setting makes Terraform reject any plan that would destroy the resource:

```hcl
resource "aws_db_instance" "prod_orders" {
  # ... engine, size, storage ...

  lifecycle {
    prevent_destroy = true
  }
}
```

Read the caveat in the [Terraform docs](https://developer.hashicorp.com/terraform/language/meta-arguments/lifecycle): "This rule doesn't prevent Terraform from destroying a resource if you remove its configuration." An agent that deletes the block and then applies has removed the guard. That is one more reason the apply step belongs in a reviewed pipeline.

Also learn what your platform does on delete. Railway's dashboard had a 48-hour delay before the API did. Know whether your provider's deletes are immediate or soft, through every interface you use.

### 5. Connect agents to databases with read-only roles

Most of what a coding agent needs from a database is reading: checking a schema, sampling rows, explaining a query. Give it a role that can only do that. In PostgreSQL, the predefined [`pg_read_all_data`](https://www.postgresql.org/docs/18/predefined-roles.html) role grants read access as if the role had `SELECT` on all tables, views and sequences and `USAGE` on all schemas:

```sql
CREATE ROLE coding_agent LOGIN;            -- set the password through your secrets manager
GRANT pg_read_all_data TO coding_agent;
ALTER ROLE coding_agent SET statement_timeout = '30s';
```

The timeout stops a careless full-table query from running for an hour. Point the role at a staging copy or a read replica where you can, not the primary.

### 6. Plan first, then a person approves anything destructive

For every destructive operation (dropping, truncating, deleting volumes, destroying infrastructure, running migrations against production), split the work into two steps:

1. **Plan.** The agent produces the exact command, migration or `terraform plan`, plus what it will affect.
2. **Approve and run.** A person reviews it, and a separate process with its own credentials runs it once.

The agent never holds the credential that executes. If you are building your own database agents, [an approval queue for agent actions](/blog/database-agent-approval-queue/) shows one way to bind an approval to the exact change and run it once.

### 7. Practise the restore

According to [Tom's Hardware](https://www.tomshardware.com/tech-industry/artificial-intelligence/victim-of-ai-agent-that-deleted-companys-entire-database-gets-their-data-back-cloud-provider-recovers-critical-files-and-broadens-its-48-hour-delayed-delete-policy), Railway also said it is changing backups so they no longer appear unavailable in its UI. That detail matters: during an incident, you do not want to learn where your backups are, or whether they work. A backup you have never restored is a hope. Run a [restore drill](/blog/backup-restore-drill/) on a schedule, time it, and check the restored data against something independent, not just the job's "succeeded" status.

## A short checklist

Run through this before you give any AI coding tool access to a project that can reach real infrastructure:

| Check | Pass when |
|---|---|
| Credential scope | Every token in reach can do only its task, in one environment |
| Production separation | Production lives in a different account or project from dev and staging |
| Secrets on disk | No production credentials in the repo, `.env` files or shell history |
| Backup location | At least one backup copy is in a separate account the agent's credentials cannot touch |
| Backup immutability | That copy is locked for a retention period |
| Deletion protection | On for every production database, and the agent cannot turn it off |
| Database access | Agents connect with read-only roles, to staging or a replica |
| Destructive actions | Planned by the agent, approved by a person, executed by a separate process |
| Restore | A restore has been tested within the last quarter, with timing recorded |

## The takeaway

The agent in this story made a bad guess, and the agent in the Replit story ignored a freeze. You cannot rule out bad guesses. What you can do is make sure a bad guess has nowhere dangerous to go: credentials that only reach what the task needs, production kept away from development, deletes that wait or fail, and backups that no single credential can destroy.

Then the next time an agent decides to "fix" something on its own, the result is an error message, not a recovery effort.
