"""Job dispatch — routes each job to its type-specific runner."""

from clouddump import cfg, log
from clouddump.job_azure import run_az_sync
from clouddump.job_pgsql import run_pg_dump
from clouddump.job_github import run_github_backup
from clouddump.job_rsync import run_rsync_sync
from clouddump.job_imap import run_imap_sync
from clouddump.job_kopia import repository_label, run_kopia_snapshot
from clouddump.job_s3 import bucket_label, run_s3_sync

_RUNNERS = {
    "azstorage": ("blobstorages", run_az_sync),
    "pgsql": ("servers", run_pg_dump),
    "github": ("organizations", run_github_backup),
    "rsync": ("targets", run_rsync_sync),
    "imap": ("accounts", run_imap_sync),
    "kopia": ("repositories", run_kopia_snapshot),
    "s3": ("buckets", run_s3_sync),
}

# For the per-target summary at the end of each attempt. The field we read is
# typically enough to identify the target ("asset", "db.example.com", etc.).
_TARGET_LABEL_FIELDS = {
    "azstorage": "source",
    "pgsql": "host",
    "github": "name",
    "rsync": "source",
    "imap": "user",
}


def _target_label(target, job_type):
    if job_type == "kopia":
        return repository_label(target)
    if job_type == "s3":
        return bucket_label(target)
    field = _TARGET_LABEL_FIELDS.get(job_type)
    if not field:
        return "?"
    val = cfg(target, field) or "?"
    if job_type in ("azstorage", "rsync"):
        # Strip query strings and protocol noise so the label fits one line.
        val = val.split("?", 1)[0]
    return val


def execute_job(job, logfile_path, targets=None):
    """Dispatch a job to its runner. Returns ``(exit_code, failed_targets, results)``.

    Each job type may contain multiple targets (blobstorages, servers, ...).
    All are attempted even if earlier ones fail; the worst exit code wins.

    *targets* overrides the job's own list. The retry loop passes the subset that
    failed last time, so a second attempt does not re-run targets that already
    succeeded — re-syncing a healthy target is wasted work at best, and for a
    pgsql server it is a second full dump.

    *failed_targets* holds the target dicts that failed, ready to be passed back
    in as *targets* on the next attempt. *results* has one ``(target, label,
    exit_code)`` per target run, for the job report.
    """
    job_type = cfg(job, "type")

    entry = _RUNNERS.get(job_type)
    if entry is None:
        log.error("Unknown job type %s.", job_type)
        return 1, [], []

    key, runner = entry
    if targets is None:
        targets = cfg(job, key, [])
    if not targets:
        log.error("No %s configured.", key)
        return 1, [], []

    rc = 0
    results = []
    failed = []
    for target in targets:
        r = runner(target, logfile_path)
        results.append((target, _target_label(target, job_type), r))
        if r != 0:
            # Any non-zero code fails the job, a negative one too: max()
            # alone would keep 0 over it.
            rc = max(rc, r if r > 0 else 1)
            failed.append(target)

    if len(results) > 1:
        lines = [f"  {'OK  ' if r == 0 else 'FAIL'}  {label}" for _, label, r in results]
        ok = sum(1 for _, _, r in results if r == 0)
        log.info("Job summary (%d/%d OK):\n%s", ok, len(results), "\n".join(lines))
    return rc, failed, results
