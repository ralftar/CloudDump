"""Unit tests for job runners — command construction, validation, and error paths.

Every test mocks run_cmd so no external tools are needed.
"""

import logging
import os

import pytest

# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------


def _capture_cmd(monkeypatch, module_path, rc=0):
    """Patch run_cmd in *module_path* to capture the command list and return *rc*."""
    calls = []

    def fake_run_cmd(cmd, **kwargs):
        calls.append((cmd, kwargs))
        return rc

    monkeypatch.setattr(module_path, fake_run_cmd)
    return calls


@pytest.fixture(autouse=True)
def _tmp_logfile(tmp_path):
    """Provide a throwaway logfile path for every test."""
    return str(tmp_path / "test.log")


# ── Azure runner ────────────────────────────────────────────────────────────


class TestS3Runner:
    """Tests for clouddump.job_s3.run_s3_sync."""

    @staticmethod
    def _run(monkeypatch, logfile, **overrides):
        from clouddump.job_s3 import run_s3_sync

        target = {"endpoint": "s3.example.com", "bucket": "photos", "access_key": "KEYID",
                  "secret_key": "TOPSECRET", **overrides}
        calls = _capture_cmd(monkeypatch, "clouddump.job_s3.run_cmd")
        return run_s3_sync(target, logfile), calls

    def test_mirrors_the_bucket_with_the_key_in_the_environment_only(self, monkeypatch, tmp_path, _tmp_logfile):
        dest = str(tmp_path / "s3out")
        rc, calls = self._run(monkeypatch, _tmp_logfile, destination=dest)

        assert rc == 0
        cmd, kwargs = calls[0]
        assert cmd[:2] == ["rclone", "sync"]
        assert cmd[-2:] == ["source:photos", dest]
        assert "TOPSECRET" not in " ".join(cmd) and "KEYID" not in " ".join(cmd)
        assert kwargs["env"]["RCLONE_CONFIG_SOURCE_SECRET_ACCESS_KEY"] == "TOPSECRET"
        assert kwargs["env"]["RCLONE_CONFIG_SOURCE_ENDPOINT"] == "https://s3.example.com"

    def test_without_delete_destination_nothing_local_is_deleted(self, monkeypatch, tmp_path, _tmp_logfile):
        _, calls = self._run(monkeypatch, _tmp_logfile, destination=str(tmp_path / "o"),
                             delete_destination=False, prefix="/2026/")

        assert calls[0][0][1] == "copy"
        assert "source:photos/2026" in calls[0][0]

    def test_a_missing_key_fails_before_rclone_runs(self, monkeypatch, tmp_path, _tmp_logfile):
        rc, calls = self._run(monkeypatch, _tmp_logfile, destination=str(tmp_path / "o"), secret_key="")

        assert rc == 1
        assert calls == []


class TestAzureRunner:
    """Tests for clouddump.job_azure.run_az_sync."""

    @staticmethod
    def _cfg(**overrides):
        base = {
            "source": "https://account.blob.core.windows.net/container?sv=2021&sig=abc",
            "destination": "/backup/azure",
        }
        base.update(overrides)
        return base

    def test_basic_sync(self, monkeypatch, tmp_path, _tmp_logfile):
        from clouddump.job_azure import run_az_sync

        dest = str(tmp_path / "azout")
        calls = _capture_cmd(monkeypatch, "clouddump.job_azure.run_cmd")

        rc = run_az_sync(self._cfg(destination=dest), _tmp_logfile)

        assert rc == 0
        cmd = calls[0][0]
        assert cmd[0] == "azcopy"
        assert cmd[1] == "sync"
        assert "--disable-telemetry" in cmd
        assert "--delete-destination=true" in cmd

    def test_delete_disabled(self, monkeypatch, tmp_path, _tmp_logfile):
        from clouddump.job_azure import run_az_sync

        dest = str(tmp_path / "azout")
        calls = _capture_cmd(monkeypatch, "clouddump.job_azure.run_cmd")

        run_az_sync(self._cfg(destination=dest, delete_destination=False), _tmp_logfile)

        assert "--delete-destination=false" in calls[0][0]

    def test_debug_adds_log_level_flag(self, monkeypatch, tmp_path, _tmp_logfile):
        import clouddump
        from clouddump.job_azure import run_az_sync

        dest = str(tmp_path / "azout")
        calls = _capture_cmd(monkeypatch, "clouddump.job_azure.run_cmd")

        monkeypatch.setattr(clouddump, "debug", True)
        run_az_sync(self._cfg(destination=dest), _tmp_logfile)

        cmd = calls[0][0]
        # INFO keeps per-request lines without the full HTTP trace DEBUG adds.
        assert "--log-level=INFO" in cmd
        # --output-level only accepts essential/quiet/default — no verbose.
        assert not any(a.startswith("--output-level") for a in cmd)

    def test_debug_writes_azcopy_sidecar_log(self, monkeypatch, tmp_path, _tmp_logfile):
        """Debug mode copies azcopy's per-job log to a sidecar for email."""
        import glob
        import clouddump
        from clouddump import job_azure
        from clouddump.job_azure import run_az_sync

        dest = str(tmp_path / "azout")
        open(_tmp_logfile, "w").close()
        azcopy_log_dir = tmp_path / "azcopy"
        azcopy_log_dir.mkdir()
        job_log = azcopy_log_dir / "11111111-2222-3333-4444-555555555555.log"
        job_log.write_text("2026-04-20 GET https://account.blob.core.windows.net/container\nRESPONSE 200\n")
        monkeypatch.setattr(job_azure, "_AZCOPY_JOB_LOG_DIR", str(azcopy_log_dir))
        _capture_cmd(monkeypatch, "clouddump.job_azure.run_cmd")
        monkeypatch.setattr(clouddump, "debug", True)

        run_az_sync(self._cfg(destination=dest), _tmp_logfile)

        sidecars = glob.glob(f"{_tmp_logfile}.*.azcopy.log")
        assert len(sidecars) == 1
        body = open(sidecars[0], encoding="utf-8").read()
        assert "RESPONSE 200" in body
        # Sidecar lives next to the attempt log, tagged with the container name.
        assert "container.azcopy.log" in sidecars[0]
        # Main logfile must not be polluted with the verbose trace.
        main = open(_tmp_logfile, encoding="utf-8").read()
        assert "RESPONSE 200" not in main

    def test_debug_prunes_azcopy_source_after_copy(self, monkeypatch, tmp_path, _tmp_logfile):
        """Source log + scanning sibling are removed once copied to sidecar."""
        import clouddump
        from clouddump import job_azure
        from clouddump.job_azure import run_az_sync

        dest = str(tmp_path / "azout")
        open(_tmp_logfile, "w").close()
        azcopy_log_dir = tmp_path / "azcopy"
        azcopy_log_dir.mkdir()
        uuid = "11111111-2222-3333-4444-555555555555"
        job_log = azcopy_log_dir / f"{uuid}.log"
        job_log.write_text("RESPONSE 200\n")
        scanning_log = azcopy_log_dir / f"{uuid}-scanning.log"
        scanning_log.write_text("scanning...\n")
        monkeypatch.setattr(job_azure, "_AZCOPY_JOB_LOG_DIR", str(azcopy_log_dir))
        _capture_cmd(monkeypatch, "clouddump.job_azure.run_cmd")
        monkeypatch.setattr(clouddump, "debug", True)

        run_az_sync(self._cfg(destination=dest), _tmp_logfile)

        assert not job_log.exists()
        assert not scanning_log.exists()

    def test_prune_stale_azcopy_logs(self, tmp_path, monkeypatch):
        """Startup prune removes logs older than max_age; keeps recent ones."""
        import os
        import time
        from clouddump import job_azure

        azcopy_log_dir = tmp_path / "azcopy"
        azcopy_log_dir.mkdir()
        old_log = azcopy_log_dir / "old.log"
        old_log.write_text("stale\n")
        recent_log = azcopy_log_dir / "recent.log"
        recent_log.write_text("fresh\n")
        unrelated = azcopy_log_dir / "notes.txt"
        unrelated.write_text("ignore\n")

        old_mtime = time.time() - 10 * 24 * 60 * 60
        os.utime(old_log, (old_mtime, old_mtime))
        os.utime(unrelated, (old_mtime, old_mtime))
        monkeypatch.setattr(job_azure, "_AZCOPY_JOB_LOG_DIR", str(azcopy_log_dir))

        job_azure.prune_stale_azcopy_logs(max_age_seconds=7 * 24 * 60 * 60)

        assert not old_log.exists()
        assert recent_log.exists()
        # Non-*.log files are left alone.
        assert unrelated.exists()

    def test_no_debug_flags_by_default(self, monkeypatch, tmp_path, _tmp_logfile):
        import clouddump
        from clouddump.job_azure import run_az_sync

        dest = str(tmp_path / "azout")
        calls = _capture_cmd(monkeypatch, "clouddump.job_azure.run_cmd")

        monkeypatch.setattr(clouddump, "debug", False)
        run_az_sync(self._cfg(destination=dest), _tmp_logfile)

        cmd = calls[0][0]
        assert not any(a.startswith("--output-level") for a in cmd)
        assert not any(a.startswith("--log-level") for a in cmd)

    def test_missing_source(self, monkeypatch, _tmp_logfile):
        from clouddump.job_azure import run_az_sync

        rc = run_az_sync(self._cfg(source=""), _tmp_logfile)
        assert rc == 1

    def test_invalid_source_prefix(self, monkeypatch, _tmp_logfile):
        from clouddump.job_azure import run_az_sync

        rc = run_az_sync(self._cfg(source="ftp://wrong"), _tmp_logfile)
        assert rc == 1

    def test_nonzero_exit(self, monkeypatch, tmp_path, _tmp_logfile):
        from clouddump.job_azure import run_az_sync

        dest = str(tmp_path / "azout")
        _capture_cmd(monkeypatch, "clouddump.job_azure.run_cmd", rc=1)

        rc = run_az_sync(self._cfg(destination=dest), _tmp_logfile)
        assert rc == 1

    def test_creates_destination_dir(self, monkeypatch, tmp_path, _tmp_logfile):
        from clouddump.job_azure import run_az_sync

        dest = str(tmp_path / "deep" / "nested")
        _capture_cmd(monkeypatch, "clouddump.job_azure.run_cmd")

        run_az_sync(self._cfg(destination=dest), _tmp_logfile)
        assert os.path.isdir(dest)


# ── PostgreSQL runner ──────────────────────────────────────────────────────


class TestPgSQLRunner:
    """Tests for clouddump.job_pgsql.run_pg_dump — db_retries configuration."""

    @staticmethod
    def _cfg(**overrides):
        base = {
            "host": "pg.example.com",
            "port": "5432",
            "user": "backupuser",
            "pass": "secret",
            "backuppath": "/backup/pgsql",
        }
        base.update(overrides)
        return base

    @staticmethod
    def _fake_dump(monkeypatch, dest):
        """Patch pg_dump so it writes a non-empty staging file. Returns cmd list."""
        calls = []

        def fake_run_cmd(cmd, env=None, stdout=None, **kwargs):
            calls.append(cmd)
            if stdout is not None:
                stdout.write(b"PGDMP-fake")
            return 0

        monkeypatch.setattr("clouddump.job_pgsql._list_databases", lambda *a: ["testdb"])
        monkeypatch.setattr("clouddump.job_pgsql.run_cmd", fake_run_cmd)
        return calls

    def test_compress_true_omits_Z_flag(self, monkeypatch, tmp_path, _tmp_logfile):
        """The custom format compresses by default; no extra pass, no -Z."""
        from clouddump.job_pgsql import run_pg_dump

        dest = str(tmp_path / "pgout")
        calls = self._fake_dump(monkeypatch, dest)

        rc = run_pg_dump(self._cfg(backuppath=dest, compress=True), _tmp_logfile)

        assert rc == 0
        assert len(calls) == 1, "no separate compression subprocess"
        assert "-Z" not in calls[0]
        assert "bzip2" not in calls[0]

    def test_compress_false_passes_Z_zero(self, monkeypatch, tmp_path, _tmp_logfile):
        """compress:false must actually disable pg_dump's own zlib, not just skip bzip2."""
        from clouddump.job_pgsql import run_pg_dump

        dest = str(tmp_path / "pgout")
        calls = self._fake_dump(monkeypatch, dest)

        rc = run_pg_dump(self._cfg(backuppath=dest, compress=False), _tmp_logfile)

        assert rc == 0
        cmd = calls[0]
        assert cmd[cmd.index("-Z") + 1] == "0"

    def test_output_filename_has_no_bz2(self, monkeypatch, tmp_path, _tmp_logfile):
        from clouddump.job_pgsql import run_pg_dump

        dest = tmp_path / "pgout"
        self._fake_dump(monkeypatch, str(dest))

        run_pg_dump(self._cfg(backuppath=str(dest), compress=True), _tmp_logfile)

        assert sorted(p.name for p in dest.iterdir()) == ["testdb.dump"]

    def test_named_databases_are_not_listed(self, monkeypatch, tmp_path, _tmp_logfile):
        """Named databases are dumped without reading the server's list, which needs postgres."""
        from clouddump.job_pgsql import run_pg_dump

        dest = tmp_path / "pgout"
        calls = self._fake_dump(monkeypatch, str(dest))

        def no_list(*a):
            raise AssertionError("the server's list was read")

        monkeypatch.setattr("clouddump.job_pgsql._list_databases", no_list)

        rc = run_pg_dump(self._cfg(backuppath=str(dest), databases=[{"prod_nexus": None}]), _tmp_logfile)

        assert rc == 0
        assert len(calls) == 1
        assert sorted(p.name for p in dest.iterdir()) == ["prod_nexus.dump"]

    def test_custom_db_retries(self, monkeypatch, tmp_path, _tmp_logfile):
        from clouddump.job_pgsql import run_pg_dump

        dest = str(tmp_path / "pgout")
        attempts = []

        def fake_run_cmd(cmd, **kwargs):
            attempts.append(1)
            return 1  # pg_dump always fails

        monkeypatch.setattr("clouddump.job_pgsql._list_databases", lambda *a: ["testdb"])
        monkeypatch.setattr("clouddump.job_pgsql.run_cmd", fake_run_cmd)
        monkeypatch.setattr("clouddump.job_pgsql.time.sleep", lambda _: None)

        rc = run_pg_dump(self._cfg(backuppath=dest, db_retries=2, compress=False), _tmp_logfile)
        assert rc == 1
        assert len(attempts) == 2  # exactly 2, not default 3

    def test_default_db_retries(self, monkeypatch, tmp_path, _tmp_logfile):
        from clouddump.job_pgsql import run_pg_dump

        dest = str(tmp_path / "pgout")
        attempts = []

        def fake_run_cmd(cmd, **kwargs):
            attempts.append(1)
            return 1

        monkeypatch.setattr("clouddump.job_pgsql._list_databases", lambda *a: ["testdb"])
        monkeypatch.setattr("clouddump.job_pgsql.run_cmd", fake_run_cmd)
        monkeypatch.setattr("clouddump.job_pgsql.time.sleep", lambda _: None)

        rc = run_pg_dump(self._cfg(backuppath=dest, compress=False), _tmp_logfile)
        assert rc == 1
        assert len(attempts) == 3  # default

    def test_only_system_databases_returns_success(self, monkeypatch, tmp_path, _tmp_logfile, caplog):
        from clouddump.job_pgsql import run_pg_dump

        dest = str(tmp_path / "pgout")

        monkeypatch.setattr("clouddump.job_pgsql._list_databases", lambda *a: ["postgres"])

        rc = run_pg_dump(self._cfg(backuppath=dest, compress=False), _tmp_logfile)
        assert rc == 0
        assert any(r.levelno == logging.WARNING and "No databases to backup" in r.message for r in caplog.records)

    def test_cleanup_tmp_files_removes_staging_preserves_finals(self, tmp_path):
        from clouddump.job_pgsql import _cleanup_tmp_files

        # Staging files from prior crashed/aborted runs
        (tmp_path / "db1.dump.tmp").write_bytes(b"partial")
        (tmp_path / "db2.dump.tmp.bz2").write_bytes(b"partial-compressed")

        # Final dumps (must be preserved)
        (tmp_path / "db1.dump").write_bytes(b"final")
        (tmp_path / "db1.dump.bz2").write_bytes(b"final-compressed")
        (tmp_path / "db2-20240101000000.dump.bz2").write_bytes(b"final-dated")

        # Unrelated files (must be preserved)
        (tmp_path / "readme.txt").write_bytes(b"x")
        (tmp_path / "report.log").write_bytes(b"x")

        _cleanup_tmp_files(str(tmp_path))

        remaining = sorted(p.name for p in tmp_path.iterdir())
        assert remaining == [
            "db1.dump",
            "db1.dump.bz2",
            "db2-20240101000000.dump.bz2",
            "readme.txt",
            "report.log",
        ]

    def test_cleanup_tmp_files_missing_dir_is_noop(self, tmp_path):
        from clouddump.job_pgsql import _cleanup_tmp_files

        _cleanup_tmp_files(str(tmp_path / "does-not-exist"))  # must not raise


# ── GitHub runner ───────────────────────────────────────────────────────────


class TestGitHubRunner:
    """Tests for clouddump.job_github.run_github_backup."""

    @staticmethod
    def _cfg(**overrides):
        base = {
            "name": "my-org",
            "destination": "/backup/github",
            "token": "ghp_testtoken123",
        }
        base.update(overrides)
        return base

    def test_default_flags(self, monkeypatch, tmp_path, _tmp_logfile):
        """Only repos enabled by default; metadata flags off."""
        from clouddump.job_github import run_github_backup

        dest = str(tmp_path / "ghout")
        calls = _capture_cmd(monkeypatch, "clouddump.job_github.run_cmd")

        rc = run_github_backup(self._cfg(destination=dest), _tmp_logfile)

        assert rc == 0
        cmd = calls[0][0]
        assert cmd[0] == "github-backup"
        assert cmd[1] == "my-org"
        assert "--token" in cmd
        assert "--organization" in cmd
        assert "--output-directory" in cmd
        # Defaults on
        assert "--repositories" in cmd
        assert "--bare" in cmd
        # Defaults off (metadata)
        assert "--issues" not in cmd
        assert "--issue-comments" not in cmd
        assert "--pulls" not in cmd
        assert "--pull-comments" not in cmd
        assert "--labels" not in cmd
        assert "--milestones" not in cmd
        assert "--releases" not in cmd
        assert "--assets" not in cmd
        assert "--wikis" not in cmd
        assert "--fork" not in cmd
        assert "--lfs" not in cmd
        assert "--skip-archived" not in cmd

    def test_repositories_filter(self, monkeypatch, tmp_path, _tmp_logfile):
        from clouddump.job_github import run_github_backup

        dest = str(tmp_path / "ghout")
        calls = _capture_cmd(monkeypatch, "clouddump.job_github.run_cmd")

        run_github_backup(self._cfg(destination=dest, repositories=["repo-a", "repo-b"]), _tmp_logfile)

        cmd = calls[0][0]
        assert "--repository" in cmd
        idx = cmd.index("--repository")
        assert cmd[idx + 1] == "repo-a"
        idx2 = cmd.index("--repository", idx + 1)
        assert cmd[idx2 + 1] == "repo-b"

    def test_repositories_default_all(self, monkeypatch, tmp_path, _tmp_logfile):
        from clouddump.job_github import run_github_backup

        dest = str(tmp_path / "ghout")
        calls = _capture_cmd(monkeypatch, "clouddump.job_github.run_cmd")

        run_github_backup(self._cfg(destination=dest), _tmp_logfile)

        cmd = calls[0][0]
        assert "--repository" not in cmd

    def test_repos_disabled(self, monkeypatch, tmp_path, _tmp_logfile):
        from clouddump.job_github import run_github_backup

        dest = str(tmp_path / "ghout")
        calls = _capture_cmd(monkeypatch, "clouddump.job_github.run_cmd")

        run_github_backup(self._cfg(destination=dest, include_repos=False), _tmp_logfile)

        cmd = calls[0][0]
        assert "--repositories" not in cmd
        assert "--bare" not in cmd

    def test_issues_disabled(self, monkeypatch, tmp_path, _tmp_logfile):
        from clouddump.job_github import run_github_backup

        dest = str(tmp_path / "ghout")
        calls = _capture_cmd(monkeypatch, "clouddump.job_github.run_cmd")

        run_github_backup(self._cfg(destination=dest, include_issues=False), _tmp_logfile)

        cmd = calls[0][0]
        assert "--issues" not in cmd
        assert "--issue-comments" not in cmd
        assert "--issue-events" not in cmd

    def test_pulls_disabled(self, monkeypatch, tmp_path, _tmp_logfile):
        from clouddump.job_github import run_github_backup

        dest = str(tmp_path / "ghout")
        calls = _capture_cmd(monkeypatch, "clouddump.job_github.run_cmd")

        run_github_backup(self._cfg(destination=dest, include_pulls=False), _tmp_logfile)

        cmd = calls[0][0]
        assert "--pulls" not in cmd
        assert "--pull-comments" not in cmd
        assert "--pull-commits" not in cmd
        assert "--pull-details" not in cmd

    def test_labels_disabled(self, monkeypatch, tmp_path, _tmp_logfile):
        from clouddump.job_github import run_github_backup

        dest = str(tmp_path / "ghout")
        calls = _capture_cmd(monkeypatch, "clouddump.job_github.run_cmd")

        run_github_backup(self._cfg(destination=dest, include_labels=False), _tmp_logfile)

        assert "--labels" not in calls[0][0]

    def test_milestones_disabled(self, monkeypatch, tmp_path, _tmp_logfile):
        from clouddump.job_github import run_github_backup

        dest = str(tmp_path / "ghout")
        calls = _capture_cmd(monkeypatch, "clouddump.job_github.run_cmd")

        run_github_backup(self._cfg(destination=dest, include_milestones=False), _tmp_logfile)

        assert "--milestones" not in calls[0][0]

    def test_releases_disabled(self, monkeypatch, tmp_path, _tmp_logfile):
        from clouddump.job_github import run_github_backup

        dest = str(tmp_path / "ghout")
        calls = _capture_cmd(monkeypatch, "clouddump.job_github.run_cmd")

        run_github_backup(self._cfg(destination=dest, include_releases=False), _tmp_logfile)

        cmd = calls[0][0]
        assert "--releases" not in cmd
        assert "--assets" not in cmd

    def test_forks_enabled(self, monkeypatch, tmp_path, _tmp_logfile):
        from clouddump.job_github import run_github_backup

        dest = str(tmp_path / "ghout")
        calls = _capture_cmd(monkeypatch, "clouddump.job_github.run_cmd")

        run_github_backup(self._cfg(destination=dest, include_forks=True), _tmp_logfile)

        assert "--fork" in calls[0][0]

    def test_archived_disabled(self, monkeypatch, tmp_path, _tmp_logfile):
        from clouddump.job_github import run_github_backup

        dest = str(tmp_path / "ghout")
        calls = _capture_cmd(monkeypatch, "clouddump.job_github.run_cmd")

        run_github_backup(self._cfg(destination=dest, include_archived=False), _tmp_logfile)

        assert "--skip-archived" in calls[0][0]

    def test_lfs_enabled(self, monkeypatch, tmp_path, _tmp_logfile):
        from clouddump.job_github import run_github_backup

        dest = str(tmp_path / "ghout")
        calls = _capture_cmd(monkeypatch, "clouddump.job_github.run_cmd")

        run_github_backup(self._cfg(destination=dest, include_lfs=True), _tmp_logfile)

        assert "--lfs" in calls[0][0]

    def test_everything_disabled(self, monkeypatch, tmp_path, _tmp_logfile):
        """Minimal backup with all optional content turned off."""
        from clouddump.job_github import run_github_backup

        dest = str(tmp_path / "ghout")
        calls = _capture_cmd(monkeypatch, "clouddump.job_github.run_cmd")

        run_github_backup(self._cfg(
            destination=dest,
            include_repos=False,
            include_issues=False,
            include_pulls=False,
            include_labels=False,
            include_milestones=False,
            include_releases=False,
            include_wikis=False,
        ), _tmp_logfile)

        cmd = calls[0][0]
        # Core flags still present
        assert "--organization" in cmd
        assert "--incremental" in cmd
        assert "--private" in cmd
        # Everything optional gone
        for flag in ("--repositories", "--bare", "--issues", "--pulls",
                     "--labels", "--milestones", "--releases", "--assets", "--wikis"):
            assert flag not in cmd

    def test_missing_name(self, monkeypatch, _tmp_logfile):
        from clouddump.job_github import run_github_backup

        rc = run_github_backup(self._cfg(name=""), _tmp_logfile)
        assert rc == 1

    def test_missing_destination(self, monkeypatch, _tmp_logfile):
        from clouddump.job_github import run_github_backup

        rc = run_github_backup(self._cfg(destination=""), _tmp_logfile)
        assert rc == 1

    def test_missing_token(self, monkeypatch, tmp_path, _tmp_logfile):
        from clouddump.job_github import run_github_backup

        rc = run_github_backup(self._cfg(token=""), _tmp_logfile)
        assert rc == 1

    def test_nonzero_exit(self, monkeypatch, tmp_path, _tmp_logfile):
        from clouddump.job_github import run_github_backup

        dest = str(tmp_path / "ghout")
        _capture_cmd(monkeypatch, "clouddump.job_github.run_cmd", rc=1)

        rc = run_github_backup(self._cfg(destination=dest), _tmp_logfile)
        assert rc == 1

    def test_creates_destination_dir(self, monkeypatch, tmp_path, _tmp_logfile):
        from clouddump.job_github import run_github_backup

        dest = str(tmp_path / "deep" / "nested")
        _capture_cmd(monkeypatch, "clouddump.job_github.run_cmd")

        run_github_backup(self._cfg(destination=dest), _tmp_logfile)
        assert os.path.isdir(dest)

    def test_token_not_in_log(self, monkeypatch, tmp_path, _tmp_logfile):
        """Token must not leak into debug output."""
        import logging
        from clouddump.job_github import run_github_backup
        import clouddump

        dest = str(tmp_path / "ghout")
        _capture_cmd(monkeypatch, "clouddump.job_github.run_cmd")

        # Capture log output
        log_records = []
        handler = logging.Handler()
        handler.emit = lambda record: log_records.append(record.getMessage())
        clouddump.log.addHandler(handler)
        clouddump.log.setLevel("DEBUG")
        try:
            run_github_backup(self._cfg(destination=dest), _tmp_logfile)
        finally:
            clouddump.log.setLevel("INFO")
            clouddump.log.removeHandler(handler)

        log_text = "\n".join(log_records)
        assert "ghp_testtoken123" not in log_text
        assert "REDACTED" in log_text

    def test_token_file_is_outside_backup_dir(self, monkeypatch, tmp_path, _tmp_logfile):
        """A hard kill must not strand a live PAT inside the mirrored backup tree."""
        from clouddump.job_github import run_github_backup

        dest = tmp_path / "ghout"
        seen = {}

        def fake_run_cmd(cmd, **kwargs):
            seen["token_path"] = cmd[cmd.index("--token") + 1][len("file://"):]
            return 0

        monkeypatch.setattr("clouddump.job_github.run_cmd", fake_run_cmd)
        run_github_backup(self._cfg(destination=str(dest)), _tmp_logfile)

        token_path = os.path.realpath(seen["token_path"])
        assert not token_path.startswith(os.path.realpath(str(dest)))
        assert not os.path.exists(token_path)

    def test_no_token_residue_in_destination(self, monkeypatch, tmp_path, _tmp_logfile):
        """Even mid-run, the destination holds no token-shaped file."""
        from clouddump.job_github import run_github_backup

        dest = tmp_path / "ghout"
        during = {}

        def fake_run_cmd(cmd, **kwargs):
            during["entries"] = os.listdir(str(dest))
            return 0

        monkeypatch.setattr("clouddump.job_github.run_cmd", fake_run_cmd)
        run_github_backup(self._cfg(destination=str(dest)), _tmp_logfile)

        assert during["entries"] == []


# ── Rsync runner ───────────────────────────────────────────────────────────


class TestRsyncRunner:
    """Tests for clouddump.job_rsync.run_rsync_sync."""

    @staticmethod
    def _cfg(**overrides):
        base = {
            "source": "user@server.example.com:/data/important",
            "destination": "/backup/rsync",
            "ssh_key": "/config/id_ed25519",
        }
        base.update(overrides)
        return base

    def test_basic_sync(self, monkeypatch, tmp_path, _tmp_logfile):
        from clouddump.job_rsync import run_rsync_sync

        dest = str(tmp_path / "rsyncout")
        calls = _capture_cmd(monkeypatch, "clouddump.job_rsync.run_cmd")

        rc = run_rsync_sync(self._cfg(destination=dest), _tmp_logfile)

        assert rc == 0
        assert len(calls) == 1
        cmd = calls[0][0]
        assert cmd[0] == "rsync"
        assert "-az" in cmd
        assert "--delete" in cmd
        assert "user@server.example.com:/data/important" in cmd
        assert dest in cmd

    def test_ssh_options(self, monkeypatch, tmp_path, _tmp_logfile):
        from clouddump.job_rsync import run_rsync_sync

        dest = str(tmp_path / "rsyncout")
        calls = _capture_cmd(monkeypatch, "clouddump.job_rsync.run_cmd")

        run_rsync_sync(self._cfg(destination=dest, ssh_port="2222"), _tmp_logfile)

        cmd = calls[0][0]
        idx = cmd.index("-e")
        ssh_cmd = cmd[idx + 1]
        assert "-i /config/id_ed25519" in ssh_cmd
        assert "-p 2222" in ssh_cmd
        assert "StrictHostKeyChecking=accept-new" in ssh_cmd
        assert "BatchMode=yes" in ssh_cmd

    def test_default_ssh_port(self, monkeypatch, tmp_path, _tmp_logfile):
        from clouddump.job_rsync import run_rsync_sync

        dest = str(tmp_path / "rsyncout")
        calls = _capture_cmd(monkeypatch, "clouddump.job_rsync.run_cmd")

        run_rsync_sync(self._cfg(destination=dest), _tmp_logfile)

        cmd = calls[0][0]
        idx = cmd.index("-e")
        ssh_cmd = cmd[idx + 1]
        assert "-p 22" in ssh_cmd

    def test_delete_disabled(self, monkeypatch, tmp_path, _tmp_logfile):
        from clouddump.job_rsync import run_rsync_sync

        dest = str(tmp_path / "rsyncout")
        calls = _capture_cmd(monkeypatch, "clouddump.job_rsync.run_cmd")

        run_rsync_sync(self._cfg(destination=dest, delete_destination=False), _tmp_logfile)

        assert "--delete" not in calls[0][0]

    def test_exclude_patterns(self, monkeypatch, tmp_path, _tmp_logfile):
        from clouddump.job_rsync import run_rsync_sync

        dest = str(tmp_path / "rsyncout")
        calls = _capture_cmd(monkeypatch, "clouddump.job_rsync.run_cmd")

        run_rsync_sync(self._cfg(destination=dest, exclude=["*.tmp", "cache/"]), _tmp_logfile)

        cmd = calls[0][0]
        idx1 = cmd.index("--exclude")
        assert cmd[idx1 + 1] == "*.tmp"
        idx2 = cmd.index("--exclude", idx1 + 1)
        assert cmd[idx2 + 1] == "cache/"

    def test_delete_excluded(self, monkeypatch, tmp_path, _tmp_logfile):
        from clouddump.job_rsync import run_rsync_sync

        dest = str(tmp_path / "rsyncout")
        calls = _capture_cmd(monkeypatch, "clouddump.job_rsync.run_cmd")

        run_rsync_sync(self._cfg(destination=dest, delete_excluded=True,
                                 exclude=["preview/"]), _tmp_logfile)

        cmd = calls[0][0]
        # --delete-excluded implies deletion, so --delete must also be present
        assert "--delete" in cmd
        assert "--delete-excluded" in cmd

    def test_delete_excluded_off_by_default(self, monkeypatch, tmp_path, _tmp_logfile):
        from clouddump.job_rsync import run_rsync_sync

        dest = str(tmp_path / "rsyncout")
        calls = _capture_cmd(monkeypatch, "clouddump.job_rsync.run_cmd")

        run_rsync_sync(self._cfg(destination=dest, exclude=["preview/"]), _tmp_logfile)

        assert "--delete-excluded" not in calls[0][0]

    def test_missing_source(self, monkeypatch, _tmp_logfile):
        from clouddump.job_rsync import run_rsync_sync

        rc = run_rsync_sync(self._cfg(source=""), _tmp_logfile)
        assert rc == 1

    def test_invalid_source_no_colon(self, monkeypatch, _tmp_logfile):
        from clouddump.job_rsync import run_rsync_sync

        rc = run_rsync_sync(self._cfg(source="/local/path/only"), _tmp_logfile)
        assert rc == 1

    @pytest.mark.parametrize("source", [
        "$(whoami)@host:/path",
        "user@host$(cmd):/path",
        "user@host:/path;rm -rf /",
        "user@host`id`:/path",
    ])
    def test_rejects_shell_metacharacters_in_source(self, monkeypatch, _tmp_logfile, source):
        from clouddump.job_rsync import run_rsync_sync

        rc = run_rsync_sync(self._cfg(source=source), _tmp_logfile)
        assert rc == 1

    def test_missing_ssh_key(self, monkeypatch, _tmp_logfile):
        from clouddump.job_rsync import run_rsync_sync

        rc = run_rsync_sync(self._cfg(ssh_key=""), _tmp_logfile)
        assert rc == 1

    def test_ssh_key_with_space_is_quoted(self, monkeypatch, tmp_path, _tmp_logfile):
        """rsync hands -e to a shell; an unquoted path with a space would split."""
        from clouddump.job_rsync import run_rsync_sync

        dest = str(tmp_path / "rsyncout")
        calls = _capture_cmd(monkeypatch, "clouddump.job_rsync.run_cmd")

        run_rsync_sync(self._cfg(destination=dest, ssh_key="/config/my key"), _tmp_logfile)

        cmd = calls[0][0]
        ssh_cmd = cmd[cmd.index("-e") + 1]
        assert "'/config/my key'" in ssh_cmd

    def test_ssh_key_cannot_inject(self, monkeypatch, tmp_path, _tmp_logfile):
        """A semicolon in ssh_key must stay inside one shell word."""
        from clouddump.job_rsync import run_rsync_sync
        import shlex

        dest = str(tmp_path / "rsyncout")
        calls = _capture_cmd(monkeypatch, "clouddump.job_rsync.run_cmd")

        run_rsync_sync(self._cfg(destination=dest, ssh_key="/k; touch /tmp/pwned"),
                       _tmp_logfile)

        cmd = calls[0][0]
        ssh_cmd = cmd[cmd.index("-e") + 1]
        # The whole key must survive shell-splitting as a single argument.
        assert "/k; touch /tmp/pwned" in shlex.split(ssh_cmd)

    def test_nonzero_exit(self, monkeypatch, tmp_path, _tmp_logfile):
        from clouddump.job_rsync import run_rsync_sync

        dest = str(tmp_path / "rsyncout")
        _capture_cmd(monkeypatch, "clouddump.job_rsync.run_cmd", rc=1)

        rc = run_rsync_sync(self._cfg(destination=dest), _tmp_logfile)
        assert rc == 1

    def test_creates_destination_dir(self, monkeypatch, tmp_path, _tmp_logfile):
        from clouddump.job_rsync import run_rsync_sync

        dest = str(tmp_path / "deep" / "nested" / "dir")
        _capture_cmd(monkeypatch, "clouddump.job_rsync.run_cmd")

        run_rsync_sync(self._cfg(destination=dest), _tmp_logfile)
        assert os.path.isdir(dest)

    @staticmethod
    def _stub_listing(monkeypatch, files):
        """Stub the remote listing; *files* maps path -> age in days (None = failure)."""
        import time as _t
        listing = None if files is None else {
            name: _t.time() - age * 86400 for name, age in files.items()}
        monkeypatch.setattr("clouddump.job_rsync._list_remote_files",
                            lambda *a, **kw: listing)

    def test_min_age_days_builds_filelist(self, monkeypatch, tmp_path, _tmp_logfile):
        from clouddump.job_rsync import run_rsync_sync

        dest = str(tmp_path / "rsyncout")
        calls = _capture_cmd(monkeypatch, "clouddump.job_rsync.run_cmd")
        self._stub_listing(monkeypatch, {"old/file1.txt": 60, "old/file2.log": 45, "new/x": 1})

        rc = run_rsync_sync(self._cfg(destination=dest, min_age_days=30,
                                      delete_destination=True), _tmp_logfile)

        assert rc == 0
        cmd = calls[0][0]
        assert "--files-from" in cmd
        # Deletion for aged targets is done by _prune, never rsync --delete
        assert "--delete" not in cmd

    def test_min_age_days_filelist_holds_only_old_files(self, monkeypatch, tmp_path, _tmp_logfile):
        from clouddump.job_rsync import run_rsync_sync

        dest = str(tmp_path / "rsyncout")
        seen = {}

        def fake_run(cmd, logfile_path=None):
            with open(cmd[cmd.index("--files-from") + 1]) as f:
                seen["files"] = f.read().split()
            return 0

        monkeypatch.setattr("clouddump.job_rsync.run_cmd", fake_run)
        self._stub_listing(monkeypatch, {"old/a": 60, "new/b": 1})

        run_rsync_sync(self._cfg(destination=dest, min_age_days=30,
                                 delete_destination=False), _tmp_logfile)
        assert seen["files"] == ["old/a"]

    def test_min_age_days_no_delete(self, monkeypatch, tmp_path, _tmp_logfile):
        from clouddump.job_rsync import run_rsync_sync

        dest = str(tmp_path / "rsyncout")
        calls = _capture_cmd(monkeypatch, "clouddump.job_rsync.run_cmd")
        self._stub_listing(monkeypatch, {"old/file.txt": 60})
        pruned = []
        monkeypatch.setattr("clouddump.job_rsync._prune_aged_orphans",
                            lambda *a: pruned.append(a) or 0)

        run_rsync_sync(self._cfg(destination=dest, min_age_days=30, delete_destination=False), _tmp_logfile)

        cmd = calls[0][0]
        assert "--files-from" in cmd
        assert "--delete" not in cmd
        assert pruned == []

    def test_min_age_days_prunes_after_successful_sync(self, monkeypatch, tmp_path, _tmp_logfile):
        from clouddump.job_rsync import run_rsync_sync

        dest = str(tmp_path / "rsyncout")
        _capture_cmd(monkeypatch, "clouddump.job_rsync.run_cmd")
        self._stub_listing(monkeypatch, {"old/file.txt": 60})
        pruned = []
        monkeypatch.setattr("clouddump.job_rsync._prune_aged_orphans",
                            lambda *a: pruned.append(a) or 3)

        rc = run_rsync_sync(self._cfg(destination=dest, min_age_days=30,
                                      delete_destination=True), _tmp_logfile)
        assert rc == 0
        assert len(pruned) == 1

    def test_min_age_days_no_prune_when_rsync_fails(self, monkeypatch, tmp_path, _tmp_logfile):
        from clouddump.job_rsync import run_rsync_sync

        dest = str(tmp_path / "rsyncout")
        _capture_cmd(monkeypatch, "clouddump.job_rsync.run_cmd", rc=23)
        self._stub_listing(monkeypatch, {"old/file.txt": 60})
        pruned = []
        monkeypatch.setattr("clouddump.job_rsync._prune_aged_orphans",
                            lambda *a: pruned.append(a) or 0)

        rc = run_rsync_sync(self._cfg(destination=dest, min_age_days=30,
                                      delete_destination=True), _tmp_logfile)
        assert rc == 23
        assert pruned == []

    def test_min_age_days_refused_prune_fails_job(self, monkeypatch, tmp_path, _tmp_logfile):
        from clouddump.job_rsync import run_rsync_sync

        dest = str(tmp_path / "rsyncout")
        _capture_cmd(monkeypatch, "clouddump.job_rsync.run_cmd")
        self._stub_listing(monkeypatch, {"old/file.txt": 60})
        monkeypatch.setattr("clouddump.job_rsync._prune_aged_orphans", lambda *a: None)

        rc = run_rsync_sync(self._cfg(destination=dest, min_age_days=30,
                                      delete_destination=True), _tmp_logfile)
        assert rc == 1

    def test_min_age_days_no_files_returns_0(self, monkeypatch, tmp_path, _tmp_logfile):
        from clouddump.job_rsync import run_rsync_sync

        dest = str(tmp_path / "rsyncout")
        calls = _capture_cmd(monkeypatch, "clouddump.job_rsync.run_cmd")
        self._stub_listing(monkeypatch, {"new/x": 1})

        rc = run_rsync_sync(self._cfg(destination=dest, min_age_days=7,
                                      delete_destination=False), _tmp_logfile)

        assert rc == 0
        assert len(calls) == 0  # rsync should not have been called

    def test_min_age_days_no_old_files_still_prunes(self, monkeypatch, tmp_path, _tmp_logfile):
        """Every aged file deleted at the source: nothing to copy, but the backup must follow."""
        from clouddump.job_rsync import run_rsync_sync

        dest = str(tmp_path / "rsyncout")
        calls = _capture_cmd(monkeypatch, "clouddump.job_rsync.run_cmd")
        self._stub_listing(monkeypatch, {"new/x": 1})
        pruned = []
        monkeypatch.setattr("clouddump.job_rsync._prune_aged_orphans",
                            lambda *a: pruned.append(a) or 2)

        rc = run_rsync_sync(self._cfg(destination=dest, min_age_days=7,
                                      delete_destination=True), _tmp_logfile)
        assert rc == 0
        assert len(calls) == 0
        assert len(pruned) == 1

    def test_min_age_days_find_failure(self, monkeypatch, tmp_path, _tmp_logfile):
        from clouddump.job_rsync import run_rsync_sync

        dest = str(tmp_path / "rsyncout")
        self._stub_listing(monkeypatch, None)

        rc = run_rsync_sync(self._cfg(destination=dest, min_age_days=7,
                                      delete_destination=True), _tmp_logfile)
        assert rc == 1

    def test_min_age_days_cleans_up_tempfile(self, monkeypatch, tmp_path, _tmp_logfile):
        from clouddump.job_rsync import run_rsync_sync

        dest = str(tmp_path / "rsyncout")
        calls = _capture_cmd(monkeypatch, "clouddump.job_rsync.run_cmd")
        self._stub_listing(monkeypatch, {"somefile.txt": 60})

        run_rsync_sync(self._cfg(destination=dest, min_age_days=5,
                                 delete_destination=False), _tmp_logfile)

        # The temp file referenced in --files-from should be cleaned up
        cmd = calls[0][0]
        idx = cmd.index("--files-from")
        filelist_path = cmd[idx + 1]
        assert not os.path.exists(filelist_path)

    def test_without_min_age_no_files_from(self, monkeypatch, tmp_path, _tmp_logfile):
        """Without min_age_days, rsync runs normally (no --files-from)."""
        from clouddump.job_rsync import run_rsync_sync

        dest = str(tmp_path / "rsyncout")
        calls = _capture_cmd(monkeypatch, "clouddump.job_rsync.run_cmd")

        run_rsync_sync(self._cfg(destination=dest), _tmp_logfile)

        cmd = calls[0][0]
        assert "--files-from" not in cmd
        assert "--delete" in cmd


class TestFindOldFiles:
    """Tests for _find_old_files — the rsync --list-only parser."""

    @staticmethod
    def _fake_proc(stdout="", returncode=0, stderr=""):
        import types
        return types.SimpleNamespace(stdout=stdout, stderr=stderr, returncode=returncode)

    def _stub_run(self, monkeypatch, stdout, rc=0):
        from clouddump import job_rsync
        captured = {}

        def fake_run(cmd, capture_output, text):
            captured["cmd"] = cmd
            return self._fake_proc(stdout=stdout, returncode=rc)

        monkeypatch.setattr(job_rsync.subprocess, "run", fake_run)
        return captured

    def test_parses_list_and_filters_by_age(self, monkeypatch):
        import time
        from clouddump.job_rsync import _find_old_files

        old_date = time.strftime("%Y/%m/%d", time.localtime(time.time() - 60 * 86400))
        new_date = time.strftime("%Y/%m/%d", time.localtime(time.time() - 1 * 86400))
        stdout = (
            f"drwxr-xr-x          4,096 {new_date} 10:00:00 .\n"
            f"-rw-r--r--           1234 {old_date} 10:00:00 old/file1.txt\n"
            f"-rw-r--r--           5678 {new_date} 10:00:00 new/file2.txt\n"
            f"-rw-r--r--            222 {old_date} 10:00:00 old/with space.log\n"
        )
        self._stub_run(monkeypatch, stdout)

        files = _find_old_files("user@h", "/srv/x", 30, ["ssh"])
        assert files == ["old/file1.txt", "old/with space.log"]

    def test_returns_none_on_rsync_failure(self, monkeypatch):
        from clouddump.job_rsync import _find_old_files

        self._stub_run(monkeypatch, stdout="", rc=23)
        assert _find_old_files("user@h", "/srv/x", 30, ["ssh"]) is None

    def test_empty_list_returns_empty(self, monkeypatch):
        from clouddump.job_rsync import _find_old_files

        self._stub_run(monkeypatch, stdout="")
        assert _find_old_files("user@h", "/srv/x", 30, ["ssh"]) == []

    def test_uses_list_only_not_shell_find(self, monkeypatch):
        from clouddump.job_rsync import _find_old_files

        captured = self._stub_run(monkeypatch, stdout="")
        _find_old_files("user@h", "/srv/x", 30, ["ssh", "-i", "key"])

        assert captured["cmd"][0] == "rsync"
        assert "--list-only" in captured["cmd"]
        # No shell redirects or find commands
        assert not any("find" in a or "2>" in a for a in captured["cmd"])



class TestPruneAgedOrphans:
    """Tests for _prune_aged_orphans against a real directory tree."""

    @staticmethod
    def _file(root, rel, age_days):
        import time as _t
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("x")
        t = _t.time() - age_days * 86400
        os.utime(path, (t, t))
        return path

    @staticmethod
    def _run(root, remote, days=30):
        import time as _t
        from clouddump.job_rsync import _prune_aged_orphans
        now = _t.time()
        listing = {name: now - age * 86400 for name, age in remote.items()}
        return _prune_aged_orphans(str(root), listing, now - days * 86400)

    def test_deletes_old_file_gone_from_remote(self, tmp_path):
        gone = self._file(tmp_path, "cam/2023/01/a.jpeg", 900)
        kept = self._file(tmp_path, "cam/2023/01/b.jpeg", 900)

        assert self._run(tmp_path, {"cam/2023/01/b.jpeg": 900, "cam/new.jpeg": 1}) == 1
        assert not gone.exists()
        assert kept.exists()

    def test_never_touches_files_newer_than_cutoff(self, tmp_path):
        recent = self._file(tmp_path, "cam/recent.jpeg", 5)

        assert self._run(tmp_path, {"cam/other.jpeg": 60}) == 0
        assert recent.exists()

    def test_removes_directories_it_emptied(self, tmp_path):
        self._file(tmp_path, "old-name/2019/03/a.jpeg", 2000)
        self._file(tmp_path, "keep/x.jpeg", 2000)

        self._run(tmp_path, {"keep/x.jpeg": 2000})
        assert not (tmp_path / "old-name").exists()
        assert (tmp_path / "keep" / "x.jpeg").exists()
        assert tmp_path.exists()

    def test_keeps_directory_with_recent_files(self, tmp_path):
        self._file(tmp_path, "cam/old.jpeg", 100)
        self._file(tmp_path, "cam/recent.jpeg", 2)

        self._run(tmp_path, {"other": 100})
        assert (tmp_path / "cam" / "recent.jpeg").exists()
        assert not (tmp_path / "cam" / "old.jpeg").exists()

    def test_refuses_on_empty_remote_listing(self, tmp_path):
        survivor = self._file(tmp_path, "cam/a.jpeg", 900)

        assert self._run(tmp_path, {}) is None
        assert survivor.exists()

    def test_skips_symlinks(self, tmp_path):
        target = self._file(tmp_path, "real.jpeg", 900)
        link = tmp_path / "link.jpeg"
        try:
            link.symlink_to(target)
        except (OSError, NotImplementedError):
            pytest.skip("symlinks not available")

        self._run(tmp_path, {"real.jpeg": 900})
        assert link.is_symlink()


# ── Kopia runner ────────────────────────────────────────────────────────────


class TestKopiaRunner:
    """Tests for clouddump.job_kopia.run_kopia_snapshot."""

    @staticmethod
    def _cfg(source, **overrides):
        base = {
            "source": source,
            "endpoint": "s3.example.com",
            "bucket": "my-bucket",
            "access_key": "AKIDEXAMPLE",
            "secret_key": "s3cr3t",
            "password": "repo-pass",
        }
        base.update(overrides)
        return base

    @staticmethod
    def _run(monkeypatch, tmp_path, target, logfile, fail=()):
        """Run with run_cmd faked; a command whose args start with any of *fail* returns 1."""
        from clouddump import job_kopia

        monkeypatch.setattr(job_kopia, "_STATE_ROOT", str(tmp_path / "state"))
        calls = []

        def fake_run_cmd(cmd, **kwargs):
            calls.append((cmd, kwargs))
            args = cmd[1:]
            return 1 if any(args[:len(f)] == list(f) for f in fail) else 0

        monkeypatch.setattr(job_kopia, "run_cmd", fake_run_cmd)
        rc = job_kopia.run_kopia_snapshot(target, logfile)
        return rc, calls

    def test_connects_snapshots_and_maintains(self, monkeypatch, tmp_path, _tmp_logfile):
        src = tmp_path / "data"
        src.mkdir()
        rc, calls = self._run(monkeypatch, tmp_path, self._cfg(str(src)), _tmp_logfile)

        assert rc == 0
        steps = [c[0][1:3] for c in calls]
        assert steps == [
            ["repository", "connect"],
            ["maintenance", "set"],
            ["snapshot", "create"],
            ["maintenance", "run"],
        ]
        connect = calls[0][0]
        assert "--bucket=my-bucket" in connect
        assert "--endpoint=s3.example.com" in connect
        assert "--override-hostname=clouddump" in connect
        assert calls[2][0][-1] == str(src)
        assert "--full" in calls[3][0]

    def test_secrets_only_in_environment(self, monkeypatch, tmp_path, _tmp_logfile):
        """Arguments are visible to every process on the host; the environment is not."""
        src = tmp_path / "data"
        src.mkdir()
        rc, calls = self._run(monkeypatch, tmp_path, self._cfg(str(src)), _tmp_logfile)

        assert rc == 0
        for cmd, kwargs in calls:
            joined = " ".join(cmd)
            for secret in ("s3cr3t", "repo-pass", "AKIDEXAMPLE"):
                assert secret not in joined
            env = kwargs["env"]
            assert env["KOPIA_PASSWORD"] == "repo-pass"
            assert env["AWS_ACCESS_KEY_ID"] == "AKIDEXAMPLE"
            assert env["AWS_SECRET_ACCESS_KEY"] == "s3cr3t"
            assert env["KOPIA_CONFIG_PATH"].startswith(str(tmp_path / "state"))

    def test_creates_repository_when_none_exists(self, monkeypatch, tmp_path, _tmp_logfile):
        src = tmp_path / "data"
        src.mkdir()
        rc, calls = self._run(monkeypatch, tmp_path, self._cfg(str(src)), _tmp_logfile,
                              fail=[("repository", "connect")])

        assert rc == 0
        create = calls[1][0]
        assert create[1:3] == ["repository", "create"]
        assert "--bucket=my-bucket" in create
        assert calls[-2][0][1:3] == ["snapshot", "create"]

    def test_fails_when_neither_connect_nor_create_works(self, monkeypatch, tmp_path, _tmp_logfile):
        """A wrong password: connect fails, and create refuses the existing data."""
        src = tmp_path / "data"
        src.mkdir()
        rc, calls = self._run(monkeypatch, tmp_path, self._cfg(str(src)), _tmp_logfile,
                              fail=[("repository", "connect"), ("repository", "create")])

        assert rc == 1
        assert not any(c[0][1:3] == ["snapshot", "create"] for c in calls)

    def test_reuses_existing_connection(self, monkeypatch, tmp_path, _tmp_logfile):
        from clouddump import job_kopia

        src = tmp_path / "data"
        src.mkdir()
        target = self._cfg(str(src))
        monkeypatch.setattr(job_kopia, "_STATE_ROOT", str(tmp_path / "state"))
        state = job_kopia._state_dir(target)
        os.makedirs(state)
        open(os.path.join(state, "repository.config"), "w").close()

        rc, calls = self._run(monkeypatch, tmp_path, target, _tmp_logfile)

        assert rc == 0
        assert calls[0][0][1:3] == ["repository", "status"]
        assert not any(c[0][1:3] == ["repository", "connect"] for c in calls)

    def test_keep_policy(self, monkeypatch, tmp_path, _tmp_logfile):
        src = tmp_path / "data"
        src.mkdir()
        target = self._cfg(str(src), keep_daily=14, keep_monthly=12)
        rc, calls = self._run(monkeypatch, tmp_path, target, _tmp_logfile)

        assert rc == 0
        policy = next(c[0] for c in calls if c[0][1:3] == ["policy", "set"])
        assert "--keep-daily=14" in policy
        assert "--keep-monthly=12" in policy
        assert not any(a.startswith("--keep-weekly") for a in policy)

    def test_object_lock_applied_every_run(self, monkeypatch, tmp_path, _tmp_logfile):
        src = tmp_path / "data"
        src.mkdir()
        target = self._cfg(str(src), object_lock_mode="GOVERNANCE", object_lock_days=365)
        rc, calls = self._run(monkeypatch, tmp_path, target, _tmp_logfile)

        assert rc == 0
        params = next(c[0] for c in calls if c[0][1:3] == ["repository", "set-parameters"])
        assert "--retention-mode=GOVERNANCE" in params
        assert "--retention-period=8760h" in params
        assert any("--extend-object-locks=true" in c[0] for c in calls if c[0][1:3] == ["maintenance", "set"])
        steps = [c[0][1:3] for c in calls]
        assert steps.index(["repository", "set-parameters"]) < steps.index(["snapshot", "create"])

    def test_object_lock_on_create(self, monkeypatch, tmp_path, _tmp_logfile):
        src = tmp_path / "data"
        src.mkdir()
        target = self._cfg(str(src), object_lock_mode="COMPLIANCE", object_lock_days=30)
        rc, calls = self._run(monkeypatch, tmp_path, target, _tmp_logfile,
                              fail=[("repository", "connect")])

        assert rc == 0
        create = next(c[0] for c in calls if c[0][1:3] == ["repository", "create"])
        assert "--retention-mode=COMPLIANCE" in create
        assert "--retention-period=720h" in create

    def test_no_object_lock_without_config(self, monkeypatch, tmp_path, _tmp_logfile):
        src = tmp_path / "data"
        src.mkdir()
        rc, calls = self._run(monkeypatch, tmp_path, self._cfg(str(src)), _tmp_logfile)

        assert rc == 0
        assert not any(c[0][1:3] == ["repository", "set-parameters"] for c in calls)

    def test_object_lock_failure_stops_before_snapshot(self, monkeypatch, tmp_path, _tmp_logfile):
        """Kopia cannot set the lock parameters: the job stops before the snapshot."""
        src = tmp_path / "data"
        src.mkdir()
        target = self._cfg(str(src), object_lock_mode="GOVERNANCE", object_lock_days=7)
        rc, calls = self._run(monkeypatch, tmp_path, target, _tmp_logfile,
                              fail=[("repository", "set-parameters")])

        assert rc == 1
        assert not any(c[0][1:3] == ["snapshot", "create"] for c in calls)

    def test_snapshot_failure_stops_before_maintenance(self, monkeypatch, tmp_path, _tmp_logfile):
        src = tmp_path / "data"
        src.mkdir()
        rc, calls = self._run(monkeypatch, tmp_path, self._cfg(str(src)), _tmp_logfile,
                              fail=[("snapshot", "create")])

        assert rc == 1
        assert not any(c[0][1:3] == ["maintenance", "run"] for c in calls)

    def test_missing_source_directory(self, monkeypatch, tmp_path, _tmp_logfile):
        rc, calls = self._run(monkeypatch, tmp_path, self._cfg(str(tmp_path / "absent")),
                              _tmp_logfile)
        assert rc == 1
        assert calls == []

    def test_missing_password(self, monkeypatch, tmp_path, _tmp_logfile):
        src = tmp_path / "data"
        src.mkdir()
        rc, calls = self._run(monkeypatch, tmp_path, self._cfg(str(src), password=""),
                              _tmp_logfile)
        assert rc == 1
        assert calls == []


# ── IMAP runner ─────────────────────────────────────────────────────────────


class TestImapRunner:
    """Tests for clouddump.job_imap.run_imap_sync."""

    @staticmethod
    def _cfg(**overrides):
        base = {
            "host": "127.0.0.1",
            "port": 1143,
            "user": "you@proton.me",
            "pass": "bridge-pass",
            "destination": "/backup/proton",
            "tls": "starttls",
        }
        base.update(overrides)
        return base

    @staticmethod
    def _capture(monkeypatch, rc=0):
        """Patch run_cmd to capture the command and the generated mbsyncrc.

        The runner removes its temp config in a finally block, so we read it
        back during the call (run_cmd is invoked before cleanup runs).
        """
        calls = []

        def fake_run_cmd(cmd, **kwargs):
            cfg_path = cmd[cmd.index("-c") + 1]
            with open(cfg_path) as f:
                config = f.read()
            calls.append({"cmd": cmd, "kwargs": kwargs, "config": config})
            return rc

        monkeypatch.setattr("clouddump.job_imap.run_cmd", fake_run_cmd)
        return calls

    def test_basic_sync(self, monkeypatch, tmp_path, _tmp_logfile):
        from clouddump.job_imap import run_imap_sync, _quote

        dest = str(tmp_path / "proton")
        calls = self._capture(monkeypatch)

        rc = run_imap_sync(self._cfg(destination=dest), _tmp_logfile)

        assert rc == 0
        assert len(calls) == 1
        cmd = calls[0]["cmd"]
        assert cmd[0] == "mbsync"
        assert cmd[1] == "-c"
        assert cmd[-1] == "clouddump"
        config = calls[0]["config"]
        assert "Host 127.0.0.1" in config
        assert "Port 1143" in config
        assert 'User "you@proton.me"' in config
        assert "TLSType STARTTLS" in config
        assert f"Path {_quote(dest + '/')}" in config

    def test_password_never_in_config(self, monkeypatch, tmp_path, _tmp_logfile):
        from clouddump.job_imap import run_imap_sync

        dest = str(tmp_path / "proton")
        calls = self._capture(monkeypatch)

        run_imap_sync(self._cfg(destination=dest, **{"pass": "s3cr3t-token"}), _tmp_logfile)

        config = calls[0]["config"]
        # The secret goes in a separate 0600 file, referenced via PassCmd.
        assert "s3cr3t-token" not in config
        assert "PassCmd " in config

    def test_mirror_mode_propagates_deletes(self, monkeypatch, tmp_path, _tmp_logfile):
        from clouddump.job_imap import run_imap_sync

        dest = str(tmp_path / "proton")
        calls = self._capture(monkeypatch)

        run_imap_sync(self._cfg(destination=dest, delete_destination=True), _tmp_logfile)

        config = calls[0]["config"]
        assert "Sync Pull" in config
        assert "Expunge Near" in config
        assert "Remove Near" in config

    def test_keep_mode_never_deletes(self, monkeypatch, tmp_path, _tmp_logfile):
        from clouddump.job_imap import run_imap_sync

        dest = str(tmp_path / "proton")
        calls = self._capture(monkeypatch)

        run_imap_sync(self._cfg(destination=dest, delete_destination=False), _tmp_logfile)

        config = calls[0]["config"]
        assert "PullNew" in config
        assert "Expunge Near" not in config
        # A folder deleted on the server must not fail the run; mbsync keeps
        # a local folder that still holds messages
        assert "Remove Near" in config
        # 'ReNew' was renamed to 'Upgrade' in isync 1.5.0 — the old keyword
        # would be rejected by the parser, breaking keep-mode entirely.
        assert "PullReNew" not in config

    def test_tls_ssl_maps_to_imaps(self, monkeypatch, tmp_path, _tmp_logfile):
        from clouddump.job_imap import run_imap_sync

        dest = str(tmp_path / "proton")
        calls = self._capture(monkeypatch)

        run_imap_sync(self._cfg(destination=dest, tls="ssl"), _tmp_logfile)

        assert "TLSType IMAPS" in calls[0]["config"]

    def test_cert_file_added(self, monkeypatch, tmp_path, _tmp_logfile):
        from clouddump.job_imap import run_imap_sync

        dest = str(tmp_path / "proton")
        calls = self._capture(monkeypatch)

        run_imap_sync(self._cfg(destination=dest, cert_file="/config/bridge.pem"), _tmp_logfile)

        assert 'CertificateFile "/config/bridge.pem"' in calls[0]["config"]

    def test_no_info_delimiter_by_default(self, monkeypatch, tmp_path, _tmp_logfile):
        """Unset means mbsync keeps the Maildir standard colon."""
        from clouddump.job_imap import run_imap_sync

        dest = str(tmp_path / "mail")
        calls = self._capture(monkeypatch)

        run_imap_sync(self._cfg(destination=dest), _tmp_logfile)

        assert "InfoDelimiter" not in calls[0]["config"]

    def test_info_delimiter_emitted(self, monkeypatch, tmp_path, _tmp_logfile):
        """A destination on an SMB share backed by Windows cannot store ':'."""
        from clouddump.job_imap import run_imap_sync

        dest = str(tmp_path / "mail")
        calls = self._capture(monkeypatch)

        run_imap_sync(self._cfg(destination=dest, info_delimiter=";"), _tmp_logfile)

        config = calls[0]["config"]
        assert "InfoDelimiter ;" in config
        # Must land inside the MaildirStore block, before SubFolders.
        assert config.index("MaildirStore") < config.index("InfoDelimiter")
        assert config.index("InfoDelimiter") < config.index("SubFolders")

    def test_exclude_patterns(self, monkeypatch, tmp_path, _tmp_logfile):
        from clouddump.job_imap import run_imap_sync

        dest = str(tmp_path / "proton")
        calls = self._capture(monkeypatch)

        run_imap_sync(self._cfg(destination=dest, exclude=["All Mail", "Spam"]), _tmp_logfile)

        config = calls[0]["config"]
        assert 'Patterns * !"All Mail" !"Spam"' in config

    def test_debug_adds_verbose_flag(self, monkeypatch, tmp_path, _tmp_logfile):
        import clouddump
        from clouddump.job_imap import run_imap_sync

        dest = str(tmp_path / "proton")
        calls = self._capture(monkeypatch)
        monkeypatch.setattr(clouddump, "debug", True)

        run_imap_sync(self._cfg(destination=dest), _tmp_logfile)

        assert "-V" in calls[0]["cmd"]

    def test_invalid_tls(self, monkeypatch, _tmp_logfile):
        from clouddump.job_imap import run_imap_sync

        rc = run_imap_sync(self._cfg(tls="bogus"), _tmp_logfile)
        assert rc == 1

    def test_invalid_host(self, monkeypatch, _tmp_logfile):
        from clouddump.job_imap import run_imap_sync

        rc = run_imap_sync(self._cfg(host="bad host;rm -rf"), _tmp_logfile)
        assert rc == 1

    def test_missing_user(self, monkeypatch, _tmp_logfile):
        from clouddump.job_imap import run_imap_sync

        rc = run_imap_sync(self._cfg(user=""), _tmp_logfile)
        assert rc == 1

    def test_config_injection_rejected(self, monkeypatch, _tmp_logfile):
        from clouddump.job_imap import run_imap_sync

        rc = run_imap_sync(self._cfg(user='evil"\nHost attacker'), _tmp_logfile)
        assert rc == 1

    def test_backslash_in_user_escaped(self, monkeypatch, tmp_path, _tmp_logfile):
        from clouddump.job_imap import run_imap_sync

        # Backslash is an mbsync in-quote escape, so a DOMAIN\user login must be
        # doubled (not rejected) — the account is still backupable.
        dest = str(tmp_path / "proton")
        calls = self._capture(monkeypatch)

        rc = run_imap_sync(self._cfg(destination=dest, user="DOMAIN\\alice"), _tmp_logfile)

        assert rc == 0
        assert r'User "DOMAIN\\alice"' in calls[0]["config"]

    def test_quote_in_exclude_escaped(self, monkeypatch, tmp_path, _tmp_logfile):
        from clouddump.job_imap import run_imap_sync

        # A folder name containing a double-quote must be escaped, not break out.
        dest = str(tmp_path / "proton")
        calls = self._capture(monkeypatch)

        rc = run_imap_sync(self._cfg(destination=dest, exclude=['Weird"Folder']), _tmp_logfile)

        assert rc == 0
        assert r'!"Weird\"Folder"' in calls[0]["config"]

    def test_destination_injection_rejected(self, monkeypatch, _tmp_logfile):
        from clouddump.job_imap import run_imap_sync

        rc = run_imap_sync(self._cfg(destination="/backup/x\nRemove Both"), _tmp_logfile)
        assert rc == 1

    def test_cert_file_injection_rejected(self, monkeypatch, _tmp_logfile):
        from clouddump.job_imap import run_imap_sync

        rc = run_imap_sync(self._cfg(cert_file="/x\nPatterns *"), _tmp_logfile)
        assert rc == 1

    def test_destination_with_space_is_quoted(self, monkeypatch, tmp_path, _tmp_logfile):
        from clouddump.job_imap import run_imap_sync, _quote

        dest = str(tmp_path / "Proton Mail")
        calls = self._capture(monkeypatch)

        rc = run_imap_sync(self._cfg(destination=dest), _tmp_logfile)

        assert rc == 0
        config = calls[0]["config"]
        assert f"Path {_quote(dest + '/')}" in config
        assert f"Inbox {_quote(dest + '/INBOX')}" in config

    def test_default_port_ssl(self, monkeypatch, tmp_path, _tmp_logfile):
        from clouddump.job_imap import run_imap_sync

        dest = str(tmp_path / "proton")
        calls = self._capture(monkeypatch)

        # tls=ssl, no explicit port -> implicit-TLS default 993
        run_imap_sync(self._cfg(destination=dest, tls="ssl", port=None), _tmp_logfile)

        assert "Port 993" in calls[0]["config"]

    def test_default_port_starttls(self, monkeypatch, tmp_path, _tmp_logfile):
        from clouddump.job_imap import run_imap_sync

        dest = str(tmp_path / "proton")
        calls = self._capture(monkeypatch)

        # tls=starttls, no explicit port -> default 143 (not 993)
        run_imap_sync(self._cfg(destination=dest, tls="starttls", port=None), _tmp_logfile)

        assert "Port 143" in calls[0]["config"]

    def test_nonzero_exit(self, monkeypatch, tmp_path, _tmp_logfile):
        from clouddump.job_imap import run_imap_sync

        dest = str(tmp_path / "proton")
        self._capture(monkeypatch, rc=1)

        rc = run_imap_sync(self._cfg(destination=dest), _tmp_logfile)
        assert rc == 1

    def test_creates_destination_dir(self, monkeypatch, tmp_path, _tmp_logfile):
        from clouddump.job_imap import run_imap_sync

        dest = str(tmp_path / "deep" / "nested" / "proton")
        self._capture(monkeypatch)

        run_imap_sync(self._cfg(destination=dest), _tmp_logfile)
        assert os.path.isdir(dest)

    def test_temp_files_cleaned_up(self, monkeypatch, tmp_path, _tmp_logfile):
        from clouddump.job_imap import run_imap_sync

        dest = str(tmp_path / "proton")
        captured = {}

        def fake_run_cmd(cmd, **kwargs):
            cfg_path = cmd[cmd.index("-c") + 1]
            # PassCmd line: cat <passfile>
            with open(cfg_path) as f:
                for line in f:
                    if line.startswith("PassCmd"):
                        captured["passfile"] = line.split("cat ", 1)[1].strip().rstrip('"')
            captured["config"] = cfg_path
            return 0

        monkeypatch.setattr("clouddump.job_imap.run_cmd", fake_run_cmd)
        run_imap_sync(self._cfg(destination=dest), _tmp_logfile)

        assert not os.path.exists(captured["config"])
        assert not os.path.exists(captured["passfile"])


# ── Job dispatch ────────────────────────────────────────────────────────────


class TestJobDispatch:
    """Tests for clouddump.jobs.execute_job — routing and multi-target handling."""

    def test_unknown_type_returns_1(self, _tmp_logfile):
        from clouddump.jobs import execute_job

        rc, failed, _ = execute_job({"type": "nonexistent"}, _tmp_logfile)
        assert rc == 1
        assert failed == []

    def test_empty_targets_returns_1(self, _tmp_logfile):
        from clouddump.jobs import execute_job

        rc, failed, _ = execute_job({"type": "azstorage", "blobstorages": []}, _tmp_logfile)
        assert rc == 1
        assert failed == []

    def test_dispatches_to_azure(self, monkeypatch, tmp_path, _tmp_logfile):
        from clouddump.jobs import execute_job
        from clouddump import jobs

        called_with = []
        monkeypatch.setattr(jobs, "_RUNNERS", {
            "azstorage": ("blobstorages", lambda target, lf: (called_with.append(target), 0)[1]),
        })

        job = {"type": "azstorage", "blobstorages": [{"source": "https://b"}]}
        rc, _, _ = execute_job(job, _tmp_logfile)

        assert rc == 0
        assert called_with == [{"source": "https://b"}]

    def test_dispatches_to_github(self, monkeypatch, tmp_path, _tmp_logfile):
        from clouddump.jobs import execute_job
        from clouddump import jobs

        called_with = []
        monkeypatch.setattr(jobs, "_RUNNERS", {
            "github": ("organizations", lambda target, lf: (called_with.append(target), 0)[1]),
        })

        job = {"type": "github", "organizations": [{"name": "org1"}]}
        rc, _, _ = execute_job(job, _tmp_logfile)

        assert rc == 0
        assert called_with == [{"name": "org1"}]

    def test_multiple_targets_all_attempted(self, monkeypatch, _tmp_logfile):
        """Even if target 1 fails, target 2 should still run."""
        from clouddump.jobs import execute_job
        from clouddump import jobs

        results = iter([1, 0])
        called = []

        def fake_runner(target, lf):
            called.append(target["id"])
            return next(results)

        monkeypatch.setattr(jobs, "_RUNNERS", {
            "azstorage": ("blobstorages", fake_runner),
        })

        job = {"type": "azstorage", "blobstorages": [{"id": "a"}, {"id": "b"}]}
        rc, _, _ = execute_job(job, _tmp_logfile)

        assert rc == 1  # worst exit code
        assert called == ["a", "b"]  # both attempted

    def test_failed_targets_are_returned(self, monkeypatch, _tmp_logfile):
        """The retry loop needs to know which targets to run again."""
        from clouddump.jobs import execute_job
        from clouddump import jobs

        a, b, c = {"id": "a"}, {"id": "b"}, {"id": "c"}
        monkeypatch.setattr(jobs, "_RUNNERS", {
            "azstorage": ("blobstorages", lambda t, lf: 0 if t["id"] == "b" else 1),
        })

        rc, failed, results = execute_job(
            {"type": "azstorage", "blobstorages": [a, b, c]}, _tmp_logfile)

        assert rc == 1
        assert failed == [a, c], "the succeeding target must not be retried"
        assert [(t, r) for t, _, r in results] == [(a, 1), (b, 0), (c, 1)],             "every target's result goes to the report"

    def test_targets_override_replaces_the_job_list(self, monkeypatch, _tmp_logfile):
        """A retry runs only the subset it is given."""
        from clouddump.jobs import execute_job
        from clouddump import jobs

        a, b, c = {"id": "a"}, {"id": "b"}, {"id": "c"}
        seen = []
        monkeypatch.setattr(jobs, "_RUNNERS", {
            "azstorage": ("blobstorages", lambda t, lf: (seen.append(t["id"]), 0)[1]),
        })

        rc, failed, _ = execute_job(
            {"type": "azstorage", "blobstorages": [a, b, c]}, _tmp_logfile, targets=[c])

        assert rc == 0
        assert seen == ["c"]
        assert failed == []

    def test_empty_targets_override_is_not_treated_as_all(self, monkeypatch, _tmp_logfile):
        """An empty subset must not silently fall back to running everything."""
        from clouddump.jobs import execute_job
        from clouddump import jobs

        seen = []
        monkeypatch.setattr(jobs, "_RUNNERS", {
            "azstorage": ("blobstorages", lambda t, lf: (seen.append(t), 0)[1]),
        })

        rc, _, _ = execute_job(
            {"type": "azstorage", "blobstorages": [{"id": "a"}]}, _tmp_logfile, targets=[])

        assert seen == []
        assert rc == 1

    def test_target_killed_by_a_signal_fails_the_job(self, monkeypatch, _tmp_logfile):
        """A negative code (Popen's death by signal) must not read as success."""
        from clouddump.jobs import execute_job
        from clouddump import jobs

        a, b = {"id": "a"}, {"id": "b"}
        monkeypatch.setattr(jobs, "_RUNNERS", {
            "azstorage": ("blobstorages", lambda t, lf: -9 if t["id"] == "b" else 0),
        })

        rc, failed, _ = execute_job(
            {"type": "azstorage", "blobstorages": [a, b]}, _tmp_logfile)

        assert rc != 0
        assert failed == [b]

    def test_multiple_targets_all_succeed(self, monkeypatch, _tmp_logfile):
        from clouddump.jobs import execute_job
        from clouddump import jobs

        monkeypatch.setattr(jobs, "_RUNNERS", {
            "azstorage": ("blobstorages", lambda t, lf: 0),
        })

        job = {"type": "azstorage", "blobstorages": [{"id": "a"}, {"id": "b"}]}
        rc, _, _ = execute_job(job, _tmp_logfile)
        assert rc == 0
