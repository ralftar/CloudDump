# CloudDump 

[![CI](https://github.com/ralftar/CloudDump/actions/workflows/ci.yaml/badge.svg)](https://github.com/ralftar/CloudDump/actions/workflows/ci.yaml)
[![Publish](https://github.com/ralftar/CloudDump/actions/workflows/publish.yaml/badge.svg)](https://github.com/ralftar/CloudDump/actions)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)

**An independent copy of your cloud data. Under your control.**

![CloudDump](cloud_dump_illustration.png)

The cloud is just someone else's computer. CloudDump pulls your persistent
data — Azure Blob Storage, PostgreSQL databases, GitHub repos, remote
servers, IMAP mailboxes — to an offsite location the cloud provider knows
nothing about. On a schedule, unattended, with email notifications when
things succeed or fail.

## Why

You store data in Azure. Your databases run in the cloud. That's
fine — until a provider has an outage, a misconfigured IAM policy deletes
your bucket, or you just want to sleep better knowing there's a copy
somewhere else — another cloud, a VPS, a NAS, wherever.

CloudDump runs as a single Docker container. Point it at your cloud
resources, tell it when to sync, and forget about it. If something breaks,
you get an email.

## Supported sources

| Source | Job type | Tool used | Auth |
|--------|----------|-----------|------|
| Azure Blob Storage | `azstorage` | [AzCopy](https://learn.microsoft.com/en-us/azure/storage/common/storage-use-azcopy-v10) | SAS token in source URL |
| S3 bucket, at any S3-compatible provider | `s3` | [rclone](https://rclone.org/s3/) | S3 access key |
| PostgreSQL | `pgsql` | [pg_dump / psql](https://www.postgresql.org/docs/current/app-pgdump.html) | Host, port, user, password |
| GitHub (org or user) | `github` | [github-backup](https://github.com/josegonzalez/python-github-backup) | Personal access token |
| Remote server (SSH) | `rsync` | [rsync](https://rsync.samba.org/) | SSH private key |
| IMAP mailbox (Proton Bridge, Gmail, etc.) | `imap` | [mbsync](https://isync.sourceforge.io/) | Host, port, user, password |
| Local directory, to an S3 Kopia repository | `kopia` | [Kopia](https://kopia.io) | S3 access key, repository password |

## Not a backup system

CloudDump is **not** a backup system. There is no rotation, no versioning,
no retention policies. It gives you a current-state copy of your data,
synced on a cron schedule. What you do with that copy — feed it into
Restic, Borg, Veeam, tape, a RAID array in your basement — is up to you.

## Features

- **Cron scheduling** — standard 5-field cron expressions (`0 3 * * *`, `*/15 * * * *`,
  `0 9-17 * * 1-5`, `0,30 * * * *`)
- **Retry & timeout** — configurable per job (default: 3 attempts, 1-week timeout)
- **Email reports** — HTML success/failure reports that lead with what failed and why, with the logs attached
  (SSL, STARTTLS, or plain SMTP)
- **No special privileges** — runs as non-root, writes to `/backup` and `/mnt`
- **Credential redaction** — passwords, keys, tokens, PEM keys, and connection strings
  are scrubbed from all log output, logfiles, and emails automatically
- **Health endpoint** — `GET /healthz` returns last-run status as JSON (port configurable)
- **Run now** — send `SIGUSR1` to trigger all jobs immediately
- **Graceful shutdown** — SIGTERM forwarded to child processes

## Disaster recovery

CloudDump can be a key component in your disaster recovery plan. Critically,
it *pulls* data from the cloud — the cloud provider has no knowledge of your
local copy. This means a compromised or malfunctioning cloud environment
cannot delete, encrypt, or tamper with data it doesn't know exists. The
dependency flows one way: your copy depends on the cloud being reachable,
but the cloud has zero control over what you already have.

A typical DR setup:

1. **CloudDump** syncs cloud data to offsite storage on a schedule.
2. **A backup tool** (Restic, Borg, Veeam, etc.) snapshots that copy
   with versioning and retention.
3. **A dead-man switch** (e.g. [Healthchecks.io](https://healthchecks.io))
   alerts you when expected emails *stop arriving* — a silent failure is
   worse than a loud one.
4. **Regular restore drills** — periodically verify that you can actually
   restore from the local copy.

## Architecture

CloudDump is a single-process Python application in a Debian 13 container.

```
config.json ──> [Orchestrator] ──> azcopy sync
                     │          ──> rclone (S3)
                     │          ──> pg_dump / psql
                     │          ──> github-backup
                     │          ──> rsync
                     │          ──> mbsync (IMAP → Maildir)
                     │          ──> kopia (local directory → S3)
                     │
                     ├── cron scheduler (check every 60s)
                     ├── sequential job execution
                     ├── signal forwarding (SIGTERM → child)
                     └── email reports (SMTPS)
```

All jobs share a single top-level `crontab`. When the schedule triggers,
every job runs in sequence — in config order. No jobs are skipped.
This is by design: sequential execution is easier to debug, produces
clean Docker log output, keeps resource usage predictable, and avoids
contention when multiple jobs write to the same storage. It also
mirrors how backups naturally work — one thing at a time. If you need different schedules or parallel
execution, run multiple CloudDump instances with separate configurations.

### Bundled tools

| Tool | Source | Update mechanism |
|------|--------|-----------------|
| [AzCopy](https://learn.microsoft.com/en-us/azure/storage/common/storage-use-azcopy-v10) | Microsoft apt repo | Debian base image |
| [rclone](https://rclone.org) | GitHub release, version and checksum in the Dockerfile | By hand |
| [PostgreSQL client](https://www.postgresql.org/docs/current/app-pgdump.html) | PostgreSQL apt repo | Scheduled GitHub Action opens PR |
| [github-backup](https://github.com/josegonzalez/python-github-backup) | pip (requirements.txt) | Dependabot (pip) |

### Dependency update strategy

[Dependabot](https://docs.github.com/en/code-security/dependabot) runs
weekly (Monday 07:00 CET) and manages three ecosystems:

| What | How |
|------|-----|
| GitHub Actions | One PR per action bump |
| Debian base image (`docker`) | Tag bump (e.g. `13.5-slim` → `13.6-slim`) |
| Python packages (`pip`) | `requirements.txt` |

When Dependabot bumps the Debian tag, the image rebuilds from scratch
and `apt-get upgrade -y` pulls the latest versions of all apt-managed
tools (AzCopy, rsync, isync, git, etc.).

Between Debian releases, apt-managed tool versions stay fixed. This is
intentional — it keeps the image deterministic and avoids surprise
breakage from mid-cycle package updates.

The PostgreSQL client is pinned to a major version in the Dockerfile
(`postgresql-client-19`). Unlike the other apt packages, it comes from
the PostgreSQL apt repo and does not auto-update with Debian base image
bumps. A scheduled GitHub Action checks Docker Hub weekly for new major
versions and opens a PR when one is available.

## Installation

CloudDump is distributed as a Docker image from GitHub Container Registry:

```
ghcr.io/ralftar/clouddump:latest
```

Pin to a specific version for production use:

```
ghcr.io/ralftar/clouddump:v0.9.0
```

No other installation is needed. The image includes all bundled tools
(AzCopy, pg_dump, github-backup, rsync, mbsync).

## Quick start

**1. Create a config file** (see [Configuration reference](CONFIGURATION.md) for all options, [JSON Schema](config.schema.json) for editor validation)

```json
{
  "host": "myserver",
  "smtp_server": "smtp.example.com",
  "smtp_port": "465",
  "smtp_user": "alerts@example.com",
  "smtp_pass": "smtp-password",
  "mail_from": "alerts@example.com",
  "mail_to": "ops@example.com, oncall@example.com",
  "crontab": "0 3 * * *",
  "jobs": [
    {
      "type": "pgsql",
      "id": "prod-db",
      "servers": [
        {
          "host": "db.example.com",
          "port": 5432,
          "user": "postgres",
          "pass": "database-password",
          "backuppath": "/mnt/clouddump/pgsql"
        }
      ]
    }
  ]
}
```

**2. Run the container**

```sh
docker run -d --restart always \
  --name clouddump \
  -p 8080:8080 \
  --mount type=bind,source=$(pwd)/config.json,target=/config/config.json,readonly \
  --volume /backup:/mnt/clouddump \
  ghcr.io/ralftar/clouddump:latest
```

That's it. CloudDump will dump your databases to `/backup/pgsql` every day at
03:00 and email you the result.

**3. Trigger jobs manually** (optional — skip the cron wait)

```sh
docker kill -s USR1 clouddump
```

## Troubleshooting

**Container won't start** — Verify `config.json` is valid JSON and mounted at
`/config/config.json`. CloudDump validates all jobs at startup and logs errors
to stdout.

**Jobs not running** — Check your cron syntax (standard 5-field cron: `*`,
`*/N`, exact values, ranges `1-5`, lists `1,3,5`). Check container logs for
scheduling messages.

**Email not working** — CloudDump uses SMTP over SSL (port 465) by default.
Set `"smtp_security": "starttls"` for port 587, or `"smtp_security": "none"` for
plain SMTP relays. Verify the container can reach your SMTP server. Check logs
for `Failed to send email` messages.

**Report arrives without its log attachment** — the email exceeded
`email_size_limit_mb` (default 15 MB) even after gzip, so attachments were
dropped to keep the report deliverable; the log line says so at `error` level.
Some providers (e.g. Mailgun) accept oversized messages at SMTP but silently
fail to deliver them, so this guard keeps reports flowing. Raise
`email_size_limit_mb`, set `email_log_attached: false`, or trim the job's log
volume (e.g. rsync `exclude`s) if you need the attachment.

**Run jobs now** — Send `SIGUSR1` to run all jobs immediately without waiting
for the cron schedule:

```sh
# Docker
docker kill -s USR1 clouddump

# Kubernetes
kubectl exec <pod> -- kill -USR1 1
```

**Debug mode** — Set `"debug": true` in your config for verbose logging.

## Monitoring

CloudDump exposes `GET /healthz` on port 8080 (configurable via `health_port`).

**Response:**

```json
{
  "status": "ok",
  "last_run": {
    "started": "2026-03-29T03:00:00+00:00",
    "finished": "2026-03-29T03:05:31+00:00",
    "finished_epoch": 1743220731,
    "jobs": 3,
    "succeeded": 3,
    "failed": 0
  },
  "jobs": {
    "prod-pg": {
      "type": "pgsql",
      "status": "success",
      "elapsed_seconds": 134,
      "finished_epoch": 1743219000,
      "rx_bytes": 1024000,
      "tx_bytes": 512
    },
    "prod-blob": {
      "type": "azstorage",
      "status": "success",
      "elapsed_seconds": 187,
      "finished_epoch": 1743219187,
      "rx_bytes": 52428800,
      "tx_bytes": 1024
    }
  }
}
```

| Field | Description |
|-------|-------------|
| `last_run` | Most recent backup run summary (`null` before first run) |
| `last_run.finished_epoch` | Unix timestamp for staleness detection |
| `jobs` | Per-job metrics from the most recent execution |
| `jobs.*.elapsed_seconds` | Job duration |
| `jobs.*.finished_epoch` | Unix timestamp of when the job finished; jobs run one after another, so each has its own |
| `jobs.*.rx_bytes` / `tx_bytes` | Network I/O (Linux only) |

**Prometheus staleness alert:**

```promql
time() - clouddump_last_run_finished > 48 * 3600
```

### Emails

CloudDump sends one startup email, one email per job, and one summary when
the whole run is done, as HTML with a plain-text alternative. A job report leads with the result of each target
(account, server, ...) and the error lines from the logs, so what failed and
why is in the message itself; the full logs are attached with
`email_log_attached`.

Subject lines follow a fixed format so they're easy to filter on:

| Subject | When |
|---------|------|
| `[Started] CloudDump {host}` | Process started, all connectivity checks passed |
| `[Degraded] CloudDump {host}` | Process started, one or more connectivity checks returned a warning |
| `[Success] CloudDump {host}: Job {job_id}` | Job succeeded on the first attempt |
| `[Warning] CloudDump {host}: Job {job_id}` | Job succeeded, but only after one or more retries |
| `[Failure] CloudDump {host}: Job {job_id}` | Job failed after all retry attempts |
| `[Success] CloudDump {host}: Summary, 7 of 7 jobs OK` | Run summary: every job succeeded (`[Warning]` if some only on a retry) |
| `[Failure] CloudDump {host}: Summary, 1 of 7 jobs failed` | Run summary: one or more jobs failed; the summary shows why |

A job with more than one target adds how many failed to a failure:
`[Failure] CloudDump {host}: Job {job_id} (1 of 2 failed)`.

## Contributing

Contributions are welcome. Please open an issue first to discuss what you'd
like to change.

## License

[MIT](LICENSE) — Copyright (c) 2026 Ralf Bjarne Taraldset
