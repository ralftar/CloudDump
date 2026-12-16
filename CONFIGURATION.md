# Configuration reference

CloudDump is configured via a single JSON file mounted at `/config/config.json`.

## Execution model

All jobs share a single top-level `crontab`. When the schedule triggers,
every job runs in sequence — in the order listed in the config file.
No jobs are skipped.

This is intentional. Sequential execution prevents resource contention
(disk I/O, network bandwidth) and keeps behavior predictable. If you need
parallel execution or isolated scheduling, run multiple CloudDump instances
with separate configurations and backup destinations.

## Unknown keys are rejected

CloudDump refuses to start if `config.json` contains a key it does not
recognise — at the top level, on a job, or on a target. The error names the key
and lists the valid ones for that position.

This is deliberate. A misspelled key is not ignorable: the option you meant to
set silently falls back to its default, and several defaults are consequential
(`delete_destination` defaults to `true`, which mirror-deletes). Unlike a server
that is merely unreachable, a misread config never recovers on its own — it just
does the wrong thing on every run. Failing to start gets noticed; a silent
default does not.

Connectivity problems are treated the opposite way: an unreachable host or a
rejected credential is logged as a warning and CloudDump starts anyway.

## Top-level settings

All settings are top-level keys in `config.json`, alongside `jobs`.

| Key | Required | Description |
|-----|----------|-------------|
| `host` | **Yes** | Instance name shown in emails and logs (e.g. `"prod-backup"`, `"dr-site"`) |
| `debug` | No | Stream tool output and debug messages to console (`true`/`false`, default `false`) |
| `log_format` | No | Log output format: `"text"` (default, human-readable) or `"json"` (structured) |
| `smtp_server` | No | SMTP server |
| `smtp_port` | No | SMTP port (465 for SSL, 25/587 for plain) |
| `smtp_user` | No | SMTP username |
| `smtp_pass` | No | SMTP password |
| `smtp_security` | No | Encryption mode: `"ssl"` (default, port 465), `"starttls"` (port 587), `"none"` (plain) |
| `mail_from` | No | Sender address (e.g. `"backup@example.com"` or `"CloudDump <backup@example.com>"`) |
| `mail_to` | No | Recipient address(es) — comma-separated or JSON array |
| `email_log_attached` | No | Attach full log file to job report emails (`true`/`false`, default `false`) |
| `email_size_limit_mb` | No | Max email size (MB, default `15`). Over this, attachments are gzipped individually; if still over, they are dropped and an error is logged. The report body always sends. |
| `crontab` | **Yes** | Standard 5-field cron expression — schedule for running all jobs |
| `health_port` | No | Port for the HTTP health endpoint (`1`–`65535`, default `8080`) |
| `health_log` | No | Log health-check HTTP requests at DEBUG level (`true`/`false`, default `false`) |



Email is optional. If SMTP is not configured, CloudDump runs silently.

`mail_from` is used directly as the `From` header. Use a bare address
(`"backup@example.com"`) or include a display name (`"CloudDump <backup@example.com>"`).
Avoid putting the email address as the display name (e.g.
`"backup@example.com <backup@example.com>"`) — mail clients like Outlook flag this
pattern as a phishing indicator.

`mail_to` accepts multiple recipients as a comma-separated string
(`"ops@example.com, oncall@example.com"`) or a JSON array
(`["ops@example.com", "oncall@example.com"]`).

## Signals

| Signal | Effect |
|--------|--------|
| `SIGTERM` / `SIGINT` | Graceful shutdown — forwards to running child process |
| `SIGUSR1` | Run all jobs immediately (skip cron schedule) |

```sh
# Docker
docker kill -s USR1 clouddump

# Kubernetes
kubectl exec deploy/clouddump -- kill -USR1 1
```

## Job fields

| Key | Required | Default | Description |
|-----|----------|---------|-------------|
| `id` | Yes | — | Unique job identifier |
| `type` | Yes | — | `azstorage`, `pgsql`, `github`, `rsync`, `imap`, `kopia`, or `s3` |
| `enabled` | No | `true` | Skip the job when `false`. Still validated at startup. |
| `timeout` | No | `604800` (7 days) | Job timeout in seconds |
| `retries` | No | `3` | Number of attempts on failure |

A job may hold several targets, and all of them are attempted even if earlier
ones fail — one bad server does not stop the rest. A retry then re-runs **only
the targets that failed**, so a target that already succeeded is not synced
again. A crash (as opposed to a target reporting failure) says nothing about
what got through, so it retries the whole job.

Plus type-specific fields (`blobstorages`, `servers`, `organizations`,
`targets`, `accounts`, `repositories`, `buckets`) — see below.

## Azure Blob Storage

```json
{
  "type": "azstorage",
  "id": "my-azure-job",

  "blobstorages": [
    {
      "source": "https://account.blob.core.windows.net/container?sv=...&sig=...",
      "destination": "/mnt/clouddump/azure",
      "delete_destination": true
    }
  ]
}
```

The source URL includes the SAS token for authentication.

## S3 bucket

```json
{
  "type": "s3",
  "id": "my-s3-job",

  "buckets": [
    {
      "endpoint": "s3.example.com",
      "bucket": "my-bucket",
      "access_key": "...",
      "secret_key": "...",
      "destination": "/mnt/clouddump/s3/my-bucket",
      "delete_destination": true
    }
  ]
}
```

- `endpoint`: S3 endpoint host, without `https://` (required).
- `bucket`: S3 bucket (required).
- `access_key`, `secret_key`: S3 credentials (required). Listing the bucket and
  reading its objects is all they need.
- `destination`: local directory (required).
- `prefix`, `region`: only the files under a key prefix, and region, where needed.
- `delete_destination`: delete local files that are gone from the bucket
  (default: `true`). An emptied bucket then empties the local copy too; with
  `false` a file once copied stays.
- `disable_tls`: plain HTTP to the endpoint, for a local test server only (default: `false`).

## PostgreSQL

```json
{
  "type": "pgsql",
  "id": "my-pg-job",

  "servers": [
    {
      "host": "db.example.com",
      "port": 5432,
      "user": "backup_user",
      "pass": "password",
      "databases": [
        { "mydb": { "tables_included": [], "tables_excluded": ["large_logs"] } }
      ],
      "databases_excluded": ["template0", "template1"],
      "backuppath": "/mnt/clouddump/pg",
      "compress": true
    }
  ]
}
```

- `databases`: explicit list with per-database table filters. If empty, all
  databases are dumped (except `databases_excluded`), listed from the database
  `postgres`; named databases are dumped without that list, so a server without
  `postgres`, as a managed one may be, needs them named.
- `compress`: compression inside `pg_dump` (default: `true`). The custom format
  is zlib-compressed by default, so this is not an extra pass — setting it to
  `false` passes `-Z 0` and produces a genuinely **uncompressed** dump. Set it
  to `false` if whatever consumes the dump does its own compression, or does
  deduplication: a compressed dump changes wholesale between runs, so a
  deduplicating store cannot see that most of the data is unchanged.
  Dumps are always written as `<database>.dump`, overwritten each run.
- `db_retries`: number of retry attempts per individual database dump (default: `3`).

## GitHub organization or user

```json
{
  "type": "github",
  "id": "my-github-job",

  "organizations": [
    {
      "name": "my-org",
      "account_type": "org",
      "destination": "/mnt/clouddump/github",
      "token": "ghp_xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx",
      "include_repos": true,
      "include_issues": true,
      "include_pulls": true,
      "include_labels": true,
      "include_milestones": true,
      "include_releases": true,
      "include_wikis": true,
      "include_forks": false,
      "include_archived": true,
      "include_lfs": false
    }
  ]
}
```

- `account_type`: `"org"` (default) for organizations, or `"user"` for personal accounts. At startup CloudDump verifies the token and account via the GitHub API.
- `token`: GitHub personal access token with `repo` and `read:org` scopes.
- `repositories`: list of specific repository names to back up (default: all repositories).
- `include_repos`: mirror-clone repositories with all branches, tags, and PR refs (default: `true`).
- `include_issues`: back up issues, comments, and events (default: `false`).
- `include_pulls`: back up pull requests, comments, commits, and details (default: `false`).
- `include_labels`: back up labels (default: `false`).
- `include_milestones`: back up milestones (default: `false`).
- `include_releases`: back up releases and assets (default: `false`).
- `include_wikis`: back up repository wikis (default: `false`).
- `include_forks`: include forked repositories (default: `false`).
- `include_archived`: include archived repositories (default: `true`).
- `include_lfs`: download Git LFS objects (default: `false`).

By default only repository code is backed up. Metadata options (issues, pulls, labels, milestones, releases, wikis) can be enabled individually but require many GitHub API calls per repository.

## Rsync over SSH

```json
{
  "type": "rsync",
  "id": "my-rsync-job",

  "targets": [
    {
      "source": "user@server.example.com:/data/important/",
      "destination": "/mnt/clouddump/rsync",
      "ssh_key": "/config/id_ed25519",
      "ssh_port": 22,
      "delete_destination": false,
      "delete_excluded": false,
      "exclude": ["*.tmp", "cache/"],
      "min_age_days": 30
    }
  ]
}
```

- `source`: remote path in `user@host:/path` format (required).
- `destination`: local backup directory (required).
- `ssh_key`: path to the SSH private key file, mounted into the container (required).
- `ssh_port`: SSH port (default: `22`).
- `delete_destination`: remove files at destination that no longer exist at source (default: `true`). Together with `min_age_days` it mirrors only the aged part: see `min_age_days`.
- `exclude`: list of rsync exclude patterns (default: none).
- `delete_excluded`: also delete `exclude`d paths from the destination (default: `false`). Implies deletion (`--delete`), so already-mirrored copies of newly-excluded paths (e.g. regenerable caches) are purged on the next run. Without this, excluded paths already present at the destination are left untouched.
- `min_age_days`: only copy files whose modification time is older than this many days (default: none — copy all files). When set, CloudDump enumerates remote files via `rsync --list-only`, filters by mtime client-side, and passes the qualifying paths to the main rsync with `--files-from`. Uses the rsync protocol only — no remote shell commands — so it works with restricted SSH accounts (forced commands, `rrsync`, etc.).

  A target with `min_age_days` must set `delete_destination` explicitly — CloudDump rejects it at startup otherwise, so deletion is never the silent consequence of adding an age filter:
  - `false`: accumulate. Nothing is ever deleted from the destination.
  - `true`: mirror the aged part. After a successful transfer, destination files older than `min_age_days` that no longer exist at the source are deleted, and directories left empty by that are removed. Files newer than the cutoff are never touched. If the source listing is empty, CloudDump refuses to delete anything and fails the job — an empty source is treated as a missing mount, not as "everything was deleted".

  `delete_excluded` cannot be combined with `min_age_days`.

The SSH key file should be mounted read-only into the container:

```sh
docker run -d \
  -v /path/to/id_ed25519:/config/id_ed25519:ro \
  -v /mnt/nas/clouddump:/backup \
  -v $(pwd)/config.json:/config/config.json:ro \
  ghcr.io/ralftar/clouddump:latest
```

SSH uses `StrictHostKeyChecking=accept-new` (auto-accepts new host keys but
rejects changed ones) and `BatchMode=yes` (never prompts for passwords).

## IMAP mailbox

Mirrors an IMAP account to a local **Maildir** — one directory per folder,
one file per message (raw RFC822). Uses [`mbsync`](https://isync.sourceforge.io/)
(isync). The sync is strictly one-directional: **the remote mailbox is never
modified**. Works against any IMAP server; the primary use case is Proton Mail
via Proton Bridge.

```json
{
  "type": "imap",
  "id": "my-mail-job",

  "accounts": [
    {
      "host": "127.0.0.1",
      "port": 1143,
      "user": "you@proton.me",
      "pass": "bridge-generated-password",
      "destination": "/mnt/clouddump/proton",
      "tls": "starttls",
      "cert_file": "/config/bridge-cert.pem",
      "delete_destination": true,
      "exclude": ["All Mail"]
    }
  ]
}
```

- `host`: IMAP server hostname or IPv4 (required). For Proton Bridge running as
  a sidecar, this is `127.0.0.1` or the compose service name.
- `port`: IMAP port. Defaults to `993` when `tls` is `"ssl"`, otherwise `143`.
  Proton Bridge listens on `1143`, so set it explicitly.
- `user`: IMAP username — usually the full email address (required).
- `pass`: IMAP password (required). For Proton this is the **Bridge-generated**
  password, not your Proton account password.
- `destination`: local Maildir root directory (required). mbsync keeps its sync
  state here, so the directory is self-contained across runs.
- `tls`: transport security — `"ssl"` (default, IMAPS), `"starttls"`, or
  `"none"`. Use `"starttls"` for Proton Bridge on port 1143.
- `cert_file`: path to a CA/cert to trust, for self-signed servers like Proton
  Bridge. Export it from Bridge's settings and mount it into the container.
- `delete_destination`: mirror mode — propagate remote deletions to the local
  copy (default: `true`). The remote mailbox is never touched. Set to `false`
  to keep messages locally after they are deleted on the server; a folder
  deleted on the server is kept locally too, with a warning in the log.
- `exclude`: IMAP folder names to skip (default: none).
- `info_delimiter`: single character separating the flag suffix in Maildir
  filenames (default: `:`, the Maildir standard). See the note below.

> **Note — `All Mail` on Gmail and Proton.** Both expose an `All Mail` folder
> that contains *every* message a second time, alongside the folder or label the
> message already lives in. Syncing it downloads and stores the whole mailbox
> twice, so exclude it:
>
> ```json
> "exclude": ["All Mail"]
> ```
>
> This is provider-specific, not general advice. Providers with plain folders —
> Fastmail, Migadu, a self-hosted Dovecot — have no such pseudo-folder, and want
> no excludes at all. Excluding a folder that does not exist is harmless, but
> excluding a real one silently skips mail, so check the folder list first.

> **Note — a destination on an SMB share backed by Windows.** Maildir names each
> message `<unique>:2,<flags>`, and NTFS cannot store a colon in a filename — it
> reserves it for alternate data streams. Writing a Maildir onto a CIFS mount
> against a Windows server therefore fails, or depends on the mount silently
> remapping the character. Set a delimiter Windows accepts:
>
> ```json
> "info_delimiter": ";"
> ```
>
> **This cannot be changed after the first sync.** mbsync would not recognise
> the existing files, would download every message again, and would leave the
> old copies behind. Decide before the first run.
>
> Rejected values: whitespace, `/` (path separator), `#` (starts a comment in
> the generated mbsyncrc), and the characters Windows reserves — picking one of
> those would defeat the point.

### Proton Mail via Proton Bridge

Proton Bridge is **not** part of the CloudDump image — it runs as its own
container (a sidecar), so it is updated on its own release cadence and its
decrypted-mail/session state stays isolated. CloudDump just points the generic
`imap` job at the Bridge's local IMAP port.

```yaml
services:
  protonmail-bridge:
    image: shenxn/protonmail-bridge:latest
    restart: unless-stopped
    volumes:
      - bridge-data:/root  # persists keychain + session across restarts

  clouddump:
    image: ghcr.io/ralftar/clouddump:latest
    restart: unless-stopped
    depends_on: [protonmail-bridge]
    volumes:
      - ./config.json:/config/config.json:ro
      - /mnt/nas/clouddump:/backup

volumes:
  bridge-data:
```

With this compose, set the account's `host` to `protonmail-bridge` (the service
name) and `port` to `1143`.

**One-time setup:** Bridge requires a single interactive login (username +
password + 2FA) that cannot be automated. Run it once:

```sh
docker exec -it protonmail-bridge protonmail-bridge --cli
# then: login   (enter credentials + 2FA), and note the Bridge IMAP password
```

After that the session is cached in the `bridge-data` volume and survives
restarts — all subsequent syncs run unattended. Proton Bridge requires a paid
Proton plan.

## Kopia repository in S3

```json
{
  "type": "kopia",
  "id": "my-kopia-job",

  "repositories": [
    {
      "source": "/mnt/clouddump",
      "endpoint": "s3.example.com",
      "bucket": "my-bucket",
      "access_key": "...",
      "secret_key": "...",
      "password": "...",
      "keep_daily": 14,
      "keep_monthly": 12
    }
  ]
}
```

- `source`: local directory to snapshot, as an absolute path (required).
- `endpoint`: S3 endpoint host, without `https://` (required).
- `bucket`: S3 bucket (required).
- `prefix`, `region`: key prefix inside the bucket, and region, where needed.
- `access_key`, `secret_key`: S3 credentials (required).
- `password`: Kopia repository password (required). Kopia encrypts the
  repository with a key derived from it; without it the repository cannot be read.
- `keep_latest`, `keep_daily`, `keep_weekly`, `keep_monthly`, `keep_annual`:
  how many snapshots Kopia keeps (Kopia's defaults: 10, 7, 4, 24 and 3).
- `object_lock_mode`, `object_lock_days`: lock every blob Kopia writes under S3
  Object Lock, in `GOVERNANCE` or `COMPLIANCE` mode, for this many days. Both
  or neither. The bucket must have Object Lock enabled. Applied on every run,
  so a change takes effect on the next one; full maintenance extends the lock
  on everything a kept snapshot still uses. S3 lets a lock be lengthened in the
  same mode and nothing else, so on an existing repository a change of mode
  leaves maintenance failing until the earlier locks run out.
- `disable_tls`: plain HTTP to the endpoint, for a local test server only (default: `false`).

Each run connects to the repository, or creates it when the bucket holds none.
Kopia refuses to create a repository over existing data, so a wrong password or
key fails the job instead of starting a second repository. A repository created
beforehand with the Kopia CLI, with whatever options it needs, is used as it is.
The run then applies the object lock and the `keep_*` policy, takes the
snapshot, and runs Kopia's full maintenance.

Jobs run in config order, so a `kopia` job listed after other jobs snapshots
what they wrote in the same run.

To restore, connect Kopia to the same bucket with the same password
(`kopia repository connect s3 ...`), then `kopia snapshot list` and
`kopia restore`.

## Storage

CloudDump writes backups to local paths (`destination` / `backuppath`).
It does not manage remote mounts — that is the host's or orchestrator's
responsibility. Use Docker bind mounts, Kubernetes PersistentVolumes,
or any storage backend your runtime supports.

Example with a Docker bind mount to a host-mounted SMB share:

```sh
docker run -d \
  -v /mnt/nas/clouddump:/backup \
  -v $(pwd)/config.json:/config/config.json:ro \
  ghcr.io/ralftar/clouddump:latest
```

Example with a Kubernetes SMB PVC:

```yaml
volumes:
  - name: backup
    persistentVolumeClaim:
      claimName: smb-clouddump
containers:
  - name: clouddump
    volumeMounts:
      - name: backup
        mountPath: /backup
```
