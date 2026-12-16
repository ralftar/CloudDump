"""S3 bucket sync job runner."""

import os
import time

import clouddump
from clouddump import cfg, log, run_cmd

REQUIRED_KEYS = ("endpoint", "bucket", "access_key", "secret_key")


def bucket_label(target):
    """Where the files are, as endpoint/bucket[/prefix], for reports."""
    parts = [cfg(target, "endpoint") or "?", cfg(target, "bucket") or "?"]
    if cfg(target, "prefix"):
        parts.append(cfg(target, "prefix").strip("/"))
    return "/".join(parts)


def source_arg(target):
    """The bucket as rclone names it, on the remote that :func:`rclone_env` defines."""
    path = cfg(target, "bucket")
    if cfg(target, "prefix"):
        path += "/" + cfg(target, "prefix").strip("/")
    return f"source:{path}"


def rclone_env(target):
    """The remote ``source``, defined in rclone's environment.

    Secrets go there and never in its arguments, which any process on the host
    can read. The empty RCLONE_CONFIG keeps rclone from looking for a file.
    """
    scheme = "http" if cfg(target, "disable_tls", False) else "https"
    return {
        **os.environ,
        "RCLONE_CONFIG": "",
        "RCLONE_CONFIG_SOURCE_TYPE": "s3",
        "RCLONE_CONFIG_SOURCE_PROVIDER": "Other",
        "RCLONE_CONFIG_SOURCE_ENDPOINT": f"{scheme}://{cfg(target, 'endpoint')}",
        "RCLONE_CONFIG_SOURCE_REGION": cfg(target, "region") or "",
        "RCLONE_CONFIG_SOURCE_ACCESS_KEY_ID": cfg(target, "access_key"),
        "RCLONE_CONFIG_SOURCE_SECRET_ACCESS_KEY": cfg(target, "secret_key"),
    }


def run_s3_sync(target, logfile_path):
    """Sync an S3 bucket to a local directory using ``rclone``."""
    destination = cfg(target, "destination")
    missing = [key for key in (*REQUIRED_KEYS, "destination") if not cfg(target, key)]
    if missing:
        log.error("Missing %s for S3 bucket %s.", ", ".join(missing), bucket_label(target))
        return 1

    label = bucket_label(target)
    os.makedirs(destination, exist_ok=True)
    log.info("Syncing S3 bucket '%s' → %s", label, destination,
             extra={"source": label, "destination": destination})

    # sync deletes local files that are gone from the bucket, copy leaves them.
    # The time compared is the one the bucket's listing gives: rclone's own
    # default asks the server once for every file, every run.
    cmd = ["rclone", "sync" if cfg(target, "delete_destination", True) else "copy",
           "--use-server-modtime", "--stats=0",
           "--log-level=INFO" if clouddump.debug else "--log-level=NOTICE",
           source_arg(target), destination]

    t0 = time.time()
    rc = run_cmd(cmd, env=rclone_env(target), logfile_path=logfile_path)
    elapsed = int(time.time() - t0)

    if rc != 0:
        log.error("S3 bucket '%s' failed in %ds", label, elapsed, extra={"source": label, "elapsed_s": elapsed})
    else:
        log.info("S3 bucket '%s' completed in %ds", label, elapsed, extra={"source": label, "elapsed_s": elapsed})
    return rc
