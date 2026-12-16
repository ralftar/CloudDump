"""Configuration loading and validation."""

import json
import os
import shlex
import shutil
import sys
import urllib.parse

from clouddump import cfg, log, validate_backup_path
from clouddump.cron import validate_cron
from clouddump.job_kopia import KEEP_KEYS, readonly_connect, repository_label
from clouddump.job_s3 import REQUIRED_KEYS, bucket_label, rclone_env, source_arg


VALID_GITHUB_ACCOUNT_TYPES = {"org", "user"}


VALID_SMTP_SECURITY = {"ssl", "starttls", "none"}
VALID_LOG_FORMATS = {"text", "json"}
CONFIG_FILE = "/config/config.json"
VALID_JOB_TYPES = {"azstorage", "pgsql", "github", "rsync", "imap", "kopia", "s3"}
_VALID_TABLE_FILTER_KEYS = {"tables_included", "tables_excluded"}
VALID_IMAP_TLS = {"ssl", "starttls", "none"}

# Characters that cannot serve as a Maildir info delimiter. '/' is a path
# separator; '#' starts a comment in the generated mbsyncrc; the rest are the
# characters Windows reserves, and picking one of those would defeat the only
# reason to change the delimiter in the first place. ':' stays allowed — it is
# the Maildir standard, and setting it explicitly is a legitimate no-op.
_BAD_INFO_DELIMITERS = set('/#*?"<>|' + chr(92))
# Every key CloudDump reads. An unrecognised key is refused at startup rather
# than ignored: a config that does not mean what it says will never fix itself,
# and the defaults it silently falls back to are not harmless (delete_destination
# defaults to true). A typo must stop the process, not arm a mirror-delete.
#
# Kept in lockstep with config.schema.json by test_schema_matches_allowed_keys.
ALLOWED_TOP_LEVEL_KEYS = {
    "host", "crontab", "jobs", "debug", "log_format",
    "health_port", "health_log",
    "smtp_server", "smtp_port", "smtp_user", "smtp_pass", "smtp_security",
    "mail_from", "mail_to", "email_log_attached", "email_size_limit_mb",
}

JOB_COMMON_KEYS = {"id", "type", "enabled", "timeout", "retries"}

# Job type -> the key holding its list of targets.
JOB_COLLECTIONS = {
    "azstorage": "blobstorages",
    "pgsql": "servers",
    "github": "organizations",
    "rsync": "targets",
    "imap": "accounts",
    "kopia": "repositories",
    "s3": "buckets",
}

TARGET_KEYS = {
    "azstorage": {"source", "destination", "delete_destination"},
    "pgsql": {"host", "port", "user", "pass", "backuppath", "databases",
              "databases_excluded", "db_retries", "compress"},
    "github": {"name", "destination", "token", "account_type", "repositories",
               "include_repos", "include_issues", "include_pulls", "include_labels",
               "include_milestones", "include_releases", "include_wikis",
               "include_forks", "include_archived", "include_lfs"},
    "rsync": {"source", "destination", "ssh_key", "ssh_port", "delete_destination",
              "delete_excluded", "exclude", "min_age_days"},
    "imap": {"host", "port", "user", "pass", "destination", "tls", "cert_file",
             "delete_destination", "exclude", "info_delimiter"},
    "kopia": {"source", "endpoint", "bucket", "prefix", "region", "disable_tls",
              "access_key", "secret_key", "password",
              "keep_latest", "keep_daily", "keep_weekly", "keep_monthly", "keep_annual",
              "object_lock_mode", "object_lock_days"},
    "s3": {"endpoint", "bucket", "prefix", "region", "disable_tls", "access_key",
           "secret_key", "destination", "delete_destination"},
}


def _report_unknown_keys(actual, allowed, where):
    """Log one error per unrecognised key. Returns the number of errors.

    Lists the valid keys rather than guessing a correction: the nearest string
    match is often the wrong one (``smtp_ssl`` scores closer to ``smtp_pass``
    than to ``smtp_security``, which is what the operator actually meant), and a
    confidently wrong suggestion costs more than none. The key sets are small
    enough to read.
    """
    unknown = sorted(set(actual) - allowed)
    if not unknown:
        return 0
    for key in unknown:
        log.error("Unknown key '%s' in %s.", key, where)
    log.error("Valid keys for %s: %s.", where, ", ".join(sorted(allowed)))
    return len(unknown)


TOOL_REQUIREMENTS = {
    "azstorage": ["azcopy"],
    "pgsql": ["pg_dump", "psql"],
    "github": ["github-backup", "git", "curl"],
    "rsync": ["rsync", "ssh"],
    "imap": ["mbsync", "curl"],
    "kopia": ["kopia"],
    "s3": ["rclone"],
}


def load_config():
    """Load and parse the JSON configuration file, or exit on failure."""
    if not os.path.isfile(CONFIG_FILE):
        log.error("Missing configuration file %s.", CONFIG_FILE)
        sys.exit(1)
    try:
        with open(CONFIG_FILE) as f:
            return json.load(f)
    except json.JSONDecodeError as exc:
        log.error("Invalid JSON in %s: %s", CONFIG_FILE, exc)
        sys.exit(1)


def validate_settings(config):
    """Validate top-level config settings. Returns error count."""
    errors = _report_unknown_keys(config, ALLOWED_TOP_LEVEL_KEYS, "the top-level configuration")
    for field in ("debug", "email_log_attached", "health_log"):
        val = config.get(field)
        if val is not None and not isinstance(val, bool):
            log.error("Setting '%s' must be true/false (boolean), got %s.", field, type(val).__name__)
            errors += 1

    smtp_security = config.get("smtp_security")
    if smtp_security is not None and smtp_security not in VALID_SMTP_SECURITY:
        log.error("Invalid smtp_security '%s'. Must be one of: %s.",
                  smtp_security, ", ".join(sorted(VALID_SMTP_SECURITY)))
        errors += 1

    log_format = config.get("log_format")
    if log_format is not None and log_format not in VALID_LOG_FORMATS:
        log.error("Invalid log_format '%s'. Must be one of: %s.",
                  log_format, ", ".join(sorted(VALID_LOG_FORMATS)))
        errors += 1

    crontab = config.get("crontab")
    if not crontab:
        log.error("Missing required top-level 'crontab'.")
        errors += 1
    else:
        cron_error = validate_cron(crontab)
        if cron_error:
            log.error("Invalid crontab '%s': %s.", crontab, cron_error)
            errors += 1

    health_port = config.get("health_port")
    if health_port is not None:
        try:
            health_port = int(health_port)
            if not 1 <= health_port <= 65535:
                raise ValueError("must be 1-65535")
        except (ValueError, TypeError) as exc:
            log.error("Invalid health_port '%s': %s.", health_port, exc)
            errors += 1

    size_limit = config.get("email_size_limit_mb")
    if size_limit is not None:
        try:
            if int(size_limit) <= 0:
                raise ValueError("must be positive")
        except (ValueError, TypeError) as exc:
            log.error("Invalid email_size_limit_mb '%s': %s.", size_limit, exc)
            errors += 1

    return errors


def validate_jobs(jobs):
    """Validate all job configs at startup. Returns (error_count, summary_text).

    Checks: required fields (id, type, crontab), duplicate IDs, type against
    VALID_JOB_TYPES allowlist, cron field count, and required external tools.
    All errors are logged; the caller decides whether to abort.
    """
    errors = 0
    seen_ids = {}
    summaries = []

    for i, job in enumerate(jobs):
        job_id = cfg(job, "id")
        if not job_id:
            log.error("Missing job ID for job index %d.", i)
            errors += 1
            continue

        if job_id in seen_ids:
            log.error("Duplicate job ID '%s' at index %d (first at %d).", job_id, i, seen_ids[job_id])
            errors += 1
        seen_ids[job_id] = i

        job_type = cfg(job, "type")
        if not job_type:
            log.error("Missing type for job ID %s.", job_id)
            errors += 1
            continue
        if job_type not in VALID_JOB_TYPES:
            log.error("Invalid job type '%s' for job ID %s. Must be one of: %s.",
                       job_type, job_id, ", ".join(sorted(VALID_JOB_TYPES)))
            errors += 1
            continue

        # Unknown keys on the job and on each of its targets.
        collection = JOB_COLLECTIONS[job_type]
        errors += _report_unknown_keys(
            job, JOB_COMMON_KEYS | {collection}, f"job ID {job_id}")
        for i_t, target in enumerate(cfg(job, collection, [])):
            if isinstance(target, dict):
                errors += _report_unknown_keys(
                    target, TARGET_KEYS[job_type],
                    f"{collection}[{i_t}] of job ID {job_id}")

        for tool in TOOL_REQUIREMENTS.get(job_type, []):
            if not shutil.which(tool):
                log.error("Required tool '%s' not found for job ID %s (type: %s).", tool, job_id, job_type)
                errors += 1

        timeout = cfg(job, "timeout", 604800)
        try:
            timeout = int(timeout)
            if timeout <= 0:
                raise ValueError("must be positive")
        except (ValueError, TypeError) as exc:
            log.error("Invalid timeout '%s' for job ID %s: %s.", timeout, job_id, exc)
            errors += 1

        retries = cfg(job, "retries", 3)
        try:
            retries = int(retries)
            if retries < 1:
                raise ValueError("must be at least 1")
        except (ValueError, TypeError) as exc:
            log.error("Invalid retries '%s' for job ID %s: %s.", retries, job_id, exc)
            errors += 1

        # Validate field types in targets
        _TARGET_BOOLS = {
            "azstorage": ("blobstorages", ["delete_destination"]),
            "pgsql": ("servers", ["compress"]),
            "github": ("organizations", [
                "include_repos", "include_issues", "include_pulls",
                "include_labels", "include_milestones", "include_releases",
                "include_wikis", "include_forks", "include_archived", "include_lfs",
            ]),
            "rsync": ("targets", ["delete_destination", "delete_excluded"]),
            "imap": ("accounts", ["delete_destination"]),
            "kopia": ("repositories", ["disable_tls"]),
            "s3": ("buckets", ["disable_tls", "delete_destination"]),
        }
        _TARGET_INTS = {
            "pgsql": ("servers", ["port", "db_retries"]),
            "rsync": ("targets", ["ssh_port", "min_age_days"]),
            "imap": ("accounts", ["port"]),
            "kopia": ("repositories", ["keep_latest", "keep_daily",
                                       "keep_weekly", "keep_monthly", "keep_annual",
                                       "object_lock_days"]),
        }
        if job_type in _TARGET_BOOLS:
            coll, fields = _TARGET_BOOLS[job_type]
            for target in cfg(job, coll, []):
                for field in fields:
                    val = target.get(field)
                    if val is not None and not isinstance(val, bool):
                        log.error("Field '%s' must be true/false (boolean) in job ID %s, got %s.",
                                  field, job_id, type(val).__name__)
                        errors += 1
        if job_type in _TARGET_INTS:
            coll, fields = _TARGET_INTS[job_type]
            for target in cfg(job, coll, []):
                for field in fields:
                    val = target.get(field)
                    if val is not None and not isinstance(val, int):
                        log.error("Field '%s' must be an integer in job ID %s, got %s.",
                                  field, job_id, type(val).__name__)
                        errors += 1

        # Validate backup paths
        path_keys = {
            "azstorage": ("blobstorages", "destination"),
            "pgsql": ("servers", "backuppath"),
            "github": ("organizations", "destination"),
            "rsync": ("targets", "destination"),
            "imap": ("accounts", "destination"),
            "s3": ("buckets", "destination"),
        }
        if job_type in path_keys:
            collection_key, field = path_keys[job_type]
            for target in cfg(job, collection_key, []):
                path_val = cfg(target, field)
                if path_val:
                    err = validate_backup_path(path_val)
                    if err:
                        log.error("Unsafe %s for job ID %s: %s", field, job_id, err)
                        errors += 1

        # With min_age_days, delete_destination means "mirror the aged part":
        # files older than the cutoff that are gone from the source are
        # deleted locally, newer files are never touched. delete_destination
        # defaults to true, so a min_age_days target must state it
        # explicitly — deletion is never the silent consequence of adding
        # an age filter. delete_excluded has no aged equivalent; refuse it.
        if job_type == "rsync":
            for target in cfg(job, "targets", []):
                if not target.get("min_age_days"):
                    continue
                if "delete_destination" not in target:
                    log.error(
                        "Target '%s' in job ID %s sets min_age_days without "
                        "delete_destination. Set it explicitly: true deletes "
                        "local files older than min_age_days that are gone "
                        "from the source, false keeps everything.",
                        cfg(target, "source"), job_id)
                    errors += 1
                if cfg(target, "delete_excluded", False):
                    log.error(
                        "Target '%s' in job ID %s sets min_age_days with "
                        "delete_excluded. The two cannot be combined.",
                        cfg(target, "source"), job_id)
                    errors += 1

        # Validate PostgreSQL table filter syntax
        if job_type == "pgsql":
            for server in cfg(job, "servers", []):
                for entry in cfg(server, "databases", []):
                    if not isinstance(entry, dict):
                        log.error("Database entry must be a dict in job ID %s, got %s.",
                                  job_id, type(entry).__name__)
                        errors += 1
                        continue
                    for dbname, tbl_cfg in entry.items():
                        if tbl_cfg is None:
                            continue
                        if not isinstance(tbl_cfg, dict):
                            log.error("Table filter for '%s' must be a dict in job ID %s, got %s.",
                                      dbname, job_id, type(tbl_cfg).__name__)
                            errors += 1
                            continue
                        unknown = set(tbl_cfg.keys()) - _VALID_TABLE_FILTER_KEYS
                        if unknown:
                            log.warning("Unknown table filter key(s) %s for '%s' in job ID %s. "
                                        "Valid keys: %s.",
                                        ", ".join(sorted(unknown)), dbname, job_id,
                                        ", ".join(sorted(_VALID_TABLE_FILTER_KEYS)))
                        for key in _VALID_TABLE_FILTER_KEYS:
                            val = tbl_cfg.get(key)
                            if val is not None and not isinstance(val, list):
                                log.error("'%s' for '%s' must be a list in job ID %s, got %s.",
                                          key, dbname, job_id, type(val).__name__)
                                errors += 1

        # Validate account_type for GitHub jobs (config error, not connectivity)
        if job_type == "github":
            for account in cfg(job, "organizations", []):
                acct_type = cfg(account, "account_type", "org")
                if acct_type not in VALID_GITHUB_ACCOUNT_TYPES:
                    acct_name = cfg(account, "name")
                    log.error("Invalid account_type '%s' for '%s' in job ID %s. Must be one of: %s.",
                              acct_type, acct_name, job_id, ", ".join(sorted(VALID_GITHUB_ACCOUNT_TYPES)))
                    errors += 1

        # Two IMAP accounts must not share a destination: mbsync keeps its sync
        # state inside the Maildir, so a shared directory means each account
        # overwrites the other's state. With delete_destination at its default
        # of true, that resolves as deletion.
        if job_type == "imap":
            seen_dests = {}
            for account in cfg(job, "accounts", []):
                dest = cfg(account, "destination")
                if not dest:
                    continue
                key = os.path.normpath(dest)
                if key in seen_dests:
                    log.error("Accounts '%s' and '%s' in job ID %s share destination "
                              "'%s'. mbsync stores its sync state there, so they would "
                              "corrupt each other. Give each account its own directory.",
                              seen_dests[key], cfg(account, "user"), job_id, dest)
                    errors += 1
                else:
                    seen_dests[key] = cfg(account, "user")

        # Validate tls mode and info_delimiter for IMAP accounts
        if job_type == "imap":
            for account in cfg(job, "accounts", []):
                delim = account.get("info_delimiter")
                if delim is not None:
                    if not isinstance(delim, str) or len(delim) != 1:
                        log.error("info_delimiter for '%s' in job ID %s must be exactly "
                                  "one character, got %r.",
                                  cfg(account, "user"), job_id, delim)
                        errors += 1
                    elif delim.isspace() or delim in _BAD_INFO_DELIMITERS:
                        log.error("info_delimiter %r for '%s' in job ID %s cannot be used. "
                                  "Not allowed: whitespace, and %s.",
                                  delim, cfg(account, "user"), job_id,
                                  " ".join(sorted(_BAD_INFO_DELIMITERS)))
                        errors += 1
                tls = cfg(account, "tls", "ssl")
                if tls not in VALID_IMAP_TLS:
                    log.error("Invalid tls '%s' for '%s' in job ID %s. Must be one of: %s.",
                              tls, cfg(account, "user"), job_id, ", ".join(sorted(VALID_IMAP_TLS)))
                    errors += 1

        # Kopia reads a keep_* of 0 as "keep none", so each must be positive.
        if job_type == "kopia":
            for repo in cfg(job, "repositories", []):
                bucket = cfg(repo, "bucket")
                source = cfg(repo, "source")
                # The container is Linux; os.path.isabs would judge by the host running the tests.
                if source and not source.startswith("/"):
                    log.error("Source '%s' for repository '%s' in job ID %s must be an "
                              "absolute path.", source, bucket, job_id)
                    errors += 1
                mode, days = repo.get("object_lock_mode"), repo.get("object_lock_days")
                if (mode is None) != (days is None):
                    log.error("Fields 'object_lock_mode' and 'object_lock_days' for repository "
                              "'%s' in job ID %s go together: give both or neither.", bucket, job_id)
                    errors += 1
                if mode is not None and mode not in ("GOVERNANCE", "COMPLIANCE"):
                    log.error("Invalid object_lock_mode '%s' for repository '%s' in job ID %s. "
                              "Must be GOVERNANCE or COMPLIANCE.", mode, bucket, job_id)
                    errors += 1
                # Kopia's full maintenance runs daily and extends the locks; a
                # lock shorter than two days would lapse between two runs.
                if isinstance(days, int) and not isinstance(days, bool) and days < 2:
                    log.error("Field 'object_lock_days' for repository '%s' in job ID %s must be "
                              "at least 2, got %d.", bucket, job_id, days)
                    errors += 1
                for key in KEEP_KEYS:
                    val = repo.get(key)
                    if isinstance(val, int) and not isinstance(val, bool) and val < 1:
                        log.error("Field '%s' for repository '%s' in job ID %s must be at "
                                  "least 1, got %d.", key, bucket, job_id, val)
                        errors += 1

        disabled_tag = "" if cfg(job, "enabled", True) else " (DISABLED)"
        summaries.append(f"ID: {job_id}{disabled_tag}\nType: {job_type}")

    return errors, "\n\n".join(summaries)


def _run_verify(cmd, label, job_id, results, env=None, timeout=15, ok_error=None):
    """Run a command and log OK/WARN. Returns the CompletedProcess or None.

    A failure whose stderr contains *ok_error* counts as OK, with that text
    as the note: an answer the job itself handles, such as storage that holds
    no repository yet.
    """
    import subprocess
    try:
        proc = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        results.append(f"WARN: {label} timed out (job {job_id})")
        log.warning("%s timed out (job %s).", label, job_id)
        return None

    # Separate benign SSH host-key acceptance notices from real errors.
    stderr_lines, host_key_notices = [], []
    for line in proc.stderr.strip().splitlines():
        (host_key_notices if "Permanently added" in line else stderr_lines).append(line)
    for notice in host_key_notices:
        log.info("%s (job %s): %s", label, job_id, notice)

    if proc.returncode == 0:
        results.append(f"OK: {label} (job {job_id})")
        log.info("%s verified (job %s).", label, job_id)
        return proc

    if ok_error and ok_error in proc.stderr:
        results.append(f"OK: {label}, {ok_error} (job {job_id})")
        log.info("%s verified, %s (job %s).", label, ok_error, job_id)
        return proc

    err = stderr_lines[-1] if stderr_lines else "failed"
    results.append(f"WARN: {label} — {err} (job {job_id})")
    log.warning("%s failed (job %s): %s", label, job_id, err)
    return None



def _verify_az_container(job, job_id, results):
    """Verify Azure Blob Storage container accessibility (warn only).

    Runs ``azcopy list`` so the probe uses the same auth/URL-parsing
    code path as the sync job. A urllib probe can accept a SAS URL
    that ``azcopy`` later rejects (e.g. when the URL's query delimiter
    is mangled), hiding failures until the scheduled job runs.
    """
    for blob in cfg(job, "blobstorages", []):
        source = cfg(blob, "source")
        if not source:
            continue
        label = f"Azure '{source.split('?')[0]}'"
        # azcopy list walks the full blob inventory; containers with ~100k+
        # blobs routinely need well over the 15s default. 150s is a practical
        # ceiling that still bounds startup.
        _run_verify(
            ["azcopy", "list", source, "--output-level=quiet", "--disable-telemetry"],
            label, job_id, results, timeout=150,
        )


def _verify_rsync_ssh(job, job_id, results):
    """Verify rsync-over-SSH connectivity (warn only).

    Uses ``rsync --list-only`` so the probe traverses the same rsync
    protocol + SSH transport the sync job uses. This also works with
    restricted remote accounts (forced commands, ``rrsync``) where a
    plain ``ssh test -d`` would fail.
    """
    for target in cfg(job, "targets", []):
        source = cfg(target, "source")
        ssh_key = cfg(target, "ssh_key")
        ssh_port = str(cfg(target, "ssh_port", "22"))
        if not source or not ssh_key or ":" not in source:
            continue
        # Quoted for the same reason as job_rsync._build_ssh_args: rsync passes
        # this string to a shell, and ssh_key is unconstrained operator input.
        ssh_cmd = (
            f"ssh -i {shlex.quote(ssh_key)} -p {shlex.quote(ssh_port)} "
            "-o StrictHostKeyChecking=accept-new "
            "-o BatchMode=yes -o ConnectTimeout=5"
        )
        _run_verify(
            ["rsync", "-n", "--list-only", "-e", ssh_cmd, f"{source}/"],
            f"rsync '{source}'", job_id, results, timeout=10,
        )


def _verify_db_connection(job, job_id, results):
    """Verify PostgreSQL credentials with SELECT 1 (warn only)."""
    for server in cfg(job, "servers", []):
        host = cfg(server, "host")
        password = cfg(server, "pass")
        if not host or not password:
            continue
        port, user = str(cfg(server, "port", "5432")), cfg(server, "user", "postgres")
        env = {**os.environ, "PGPASSWORD": password, "PGCONNECT_TIMEOUT": "5"}
        cmd = ["psql", "-h", host, "-p", port, "-U", user,
               "-d", "postgres", "-t", "-A", "-c", "SELECT 1"]
        _run_verify(cmd, f"pgsql {user}@{host}:{port}", job_id, results, env=env, timeout=10)


def _verify_imap(job, job_id, results):
    """Verify IMAP credentials by listing mailboxes via curl (warn only).

    Uses ``curl`` for parity with the other subprocess-based probes — it logs
    in and issues a LIST, exercising the same host/port/TLS path the sync job
    uses. Credentials are written to a temporary 0600 netrc file (never placed
    on the command line, where they would be visible in the process list).
    """
    import tempfile

    for account in cfg(job, "accounts", []):
        host = cfg(account, "host")
        user = cfg(account, "user")
        password = cfg(account, "pass")
        tls = cfg(account, "tls", "ssl")
        cert_file = cfg(account, "cert_file")
        if not host or not user or not password:
            continue
        # Match the sync job's TLS-aware default port (993 IMAPS, else 143).
        default_port = "993" if tls == "ssl" else "143"
        port = str(cfg(account, "port", default_port))
        scheme = "imaps" if tls == "ssl" else "imap"

        fd, netrc_path = tempfile.mkstemp(prefix="clouddump_imap_netrc_")
        try:
            with os.fdopen(fd, "w") as f:
                f.write(f"default login {user} password {password}\n")
            cmd = ["curl", "-sS", "--max-time", "10",
                   "--netrc-file", netrc_path,
                   "--url", f"{scheme}://{host}:{port}/"]
            if tls == "starttls":
                cmd.append("--ssl-reqd")
            if cert_file:
                # A pinned (often self-signed) cert is trusted by mbsync via
                # exact match without a hostname check; curl --cacert would also
                # enforce the cert SAN, falsely WARNing when the server is reached
                # by a service name (e.g. a Proton Bridge cert issued for
                # 127.0.0.1). This probe only checks reachability + auth — mbsync
                # does the real cert validation on the data path — so skip curl's
                # TLS verification when a cert is pinned.
                cmd.append("--insecure")
            _run_verify(cmd, f"imap {user}@{host}:{port}", job_id, results, timeout=15)
        finally:
            try:
                os.remove(netrc_path)
            except OSError:
                pass


def _verify_github_token(job, job_id, results):
    """Verify GitHub tokens and accounts are accessible (warn only).

    Uses ``curl`` for parity with the other subprocess-based probes and
    to keep all verify paths out of the Python HTTP stack.
    """
    for account in cfg(job, "organizations", []):
        acct_name = cfg(account, "name")
        token = cfg(account, "token")
        acct_type = cfg(account, "account_type", "org")
        if not acct_name or not token or acct_type not in VALID_GITHUB_ACCOUNT_TYPES:
            continue
        endpoint = "users" if acct_type == "user" else "orgs"
        url = f"https://api.github.com/{endpoint}/{urllib.parse.quote(acct_name, safe='')}"
        _run_verify(
            [
                "curl", "-sSf", "--max-time", "10",
                "-H", f"Authorization: Bearer {token}",
                "-H", "Accept: application/vnd.github+json",
                "-H", "User-Agent: CloudDump",
                "-o", os.devnull, url,
            ],
            f"GitHub {acct_type} '{acct_name}'", job_id, results, timeout=15,
        )


def _verify_pgsql(job, job_id, results):
    """Verify configured PostgreSQL databases and table filters (warn only).

    One connection to list databases, then one per database that has table
    filters. Skips table checks if the server is unreachable.
    """
    for server in cfg(job, "servers", []):
        host = cfg(server, "host")
        port = str(cfg(server, "port", "5432"))
        user = cfg(server, "user", "postgres")
        password = cfg(server, "pass")
        if not host or not password:
            continue
        env = {**os.environ, "PGPASSWORD": password, "PGCONNECT_TIMEOUT": "5"}

        # Collect configured database names and their table filters
        db_configs = {}  # {dbname: tbl_cfg or {}}
        for entry in cfg(server, "databases", []):
            if isinstance(entry, dict):
                for dbname, tbl_cfg in entry.items():
                    db_configs[dbname] = tbl_cfg if isinstance(tbl_cfg, dict) else {}
        if not db_configs:
            continue

        # Verify databases exist
        proc = _run_verify(
            ["psql", "-h", host, "-p", port, "-U", user, "-d", "postgres", "-t", "-A",
             "-c", "SELECT datname FROM pg_database WHERE datistemplate = false"],
            f"pgsql {user}@{host}:{port}", job_id, results, env=env, timeout=10)
        if not proc:
            continue
        actual_dbs = {line.strip() for line in proc.stdout.splitlines() if line.strip()}
        for db in db_configs:
            if db not in actual_dbs:
                results.append(f"WARN: Database '{db}' not found on {host} (job {job_id})")
                log.warning("Database '%s' not found on %s (job %s).", db, host, job_id)

        # Verify table filters for databases that exist
        for dbname, tbl_cfg in db_configs.items():
            if dbname not in actual_dbs or not tbl_cfg:
                continue
            filters = tbl_cfg.get("tables_included", []) + tbl_cfg.get("tables_excluded", [])
            if not any(t.strip() for t in filters):
                continue
            proc = _run_verify(
                ["psql", "-h", host, "-p", port, "-U", user, "-d", dbname, "-t", "-A",
                 "-c", "SELECT tablename FROM pg_tables WHERE schemaname = 'public'"],
                f"pgsql tables in '{dbname}'@{host}", job_id, results, env=env, timeout=10)
            if not proc:
                continue
            actual_tables = {line.strip() for line in proc.stdout.splitlines() if line.strip()}
            for key in ("tables_included", "tables_excluded"):
                for t in tbl_cfg.get(key, []):
                    t = t.strip()
                    if t and t not in actual_tables:
                        results.append(f"WARN: {key} '{t}' not found in {dbname}@{host} (job {job_id})")
                        log.warning("%s '%s' not found in %s@%s (job %s).", key, t, dbname, host, job_id)



def _verify_kopia(job, job_id, results):
    """Verify each Kopia repository opens with its keys and password (warn only).

    Connects read-only with Kopia itself, so the probe takes the same path as
    the job and catches a wrong password as well as a wrong key or an
    unreachable endpoint. Storage that holds no repository yet is OK: the
    first run creates it.
    """
    for target in cfg(job, "repositories", []):
        if not all(cfg(target, k) for k in ("endpoint", "bucket", "access_key", "secret_key", "password")):
            continue
        with readonly_connect(target) as (cmd, env):
            _run_verify(cmd, f"Kopia repository {repository_label(target)}", job_id, results,
                        env=env, timeout=60, ok_error="repository not initialized")


def _verify_s3(job, job_id, results):
    """Verify each S3 bucket can be listed with its key (warn only).

    Lists the top level with rclone itself, so the probe takes the same path
    as the job.
    """
    for target in cfg(job, "buckets", []):
        if not all(cfg(target, k) for k in REQUIRED_KEYS):
            continue
        _run_verify(["rclone", "lsf", "--max-depth=1", "--retries=1", source_arg(target)],
                    f"S3 bucket {bucket_label(target)}", job_id, results,
                    env=rclone_env(target), timeout=60)


def verify_connectivity(jobs):
    """Run connectivity checks for all jobs (warn only).

    Returns a list of result strings for inclusion in the startup email.
    """
    results = []
    for job in jobs:
        job_id = cfg(job, "id")
        job_type = cfg(job, "type")
        if not job_id or not job_type:
            continue
        if not cfg(job, "enabled", True):
            continue

        if job_type == "azstorage":
            _verify_az_container(job, job_id, results)

        if job_type == "pgsql":
            if any(cfg(s, "databases", []) for s in cfg(job, "servers", [])):
                _verify_pgsql(job, job_id, results)
            else:
                _verify_db_connection(job, job_id, results)

        if job_type == "rsync":
            _verify_rsync_ssh(job, job_id, results)

        if job_type == "github":
            _verify_github_token(job, job_id, results)

        if job_type == "imap":
            _verify_imap(job, job_id, results)

        if job_type == "kopia":
            _verify_kopia(job, job_id, results)

        if job_type == "s3":
            _verify_s3(job, job_id, results)

    return results
