from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import distiller
import operations


class DistillerReliabilityTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.state = self.root / "distiller"
        env = patch.dict(os.environ, {
            "HOME": str(self.root),
            "AKB_CONFIG": str(ROOT / "config.example.json"),
            "AKB_VAULT": str(self.root / "vault"),
            "AKB_STATE_DB": str(self.root / "state.sqlite3"),
            "AKB_SYNC_STATE_DIR": str(self.root / "sync"),
            "AKB_DISTILLER_STATE_DIR": str(self.state),
            "AKB_DISTILLER_CONFIG": str(self.root / "absent.json"),
            "AKB_DISTILLER_ENABLED": "1",
            "AKB_DISTILLER_AUTOSTART": "0",
        }, clear=True)
        env.start()
        self.addCleanup(env.stop)
        self.settings = distiller.load_settings()
        self.queue_dir, self.failed_dir, self.lock_path = distiller.queue_paths(self.settings)

    def add_failure(self, key, error, age_hours):
        failed_at = (datetime.now(timezone.utc) - timedelta(hours=age_hours)).isoformat()
        distiller.atomic_write_json(self.failed_dir / f"{key}.json", {
            "last_error": error,
            "failed_at": failed_at,
        })

    def add_job(self):
        with distiller.queue_state_lock(self.settings):
            distiller._put_job(self.settings, "queue", "late", {"not_before": 0})

    def test_recent_401_makes_runtime_error_without_starting_worker(self):
        self.add_failure("auth", "HTTP 401: Unauthorized", 23)
        failed_path = self.failed_dir / "auth.json"
        before = failed_path.read_bytes()
        with patch.object(distiller, "spawn_worker") as spawn, patch.object(distiller, "request_model") as request:
            report = operations.runtime_report()
        self.assertEqual(report["status"], "error")
        self.assertIn({"code": "distillation_auth_failing", "severity": "error"}, report["issues"])
        status = report["components"]["distiller"]
        self.assertEqual(status["recent_auth_failures"], 1)
        self.assertEqual(status["auth_alert_window_hours"], 24)
        self.assertEqual(report["cloud_requests"], 0)
        spawn.assert_not_called()
        request.assert_not_called()
        self.assertEqual(failed_path.read_bytes(), before)
        self.assertFalse(distiller.queue_store(self.settings).db_path.exists())
        self.assertFalse(self.lock_path.exists())

    def test_old_future_and_other_errors_do_not_trigger_auth_alert(self):
        self.add_failure("old", "HTTP 401", 25)
        self.add_failure("future", "HTTP 403", -1)
        self.add_failure("server", "HTTP 500", 1)
        report = operations.runtime_report()
        self.assertEqual(report["status"], "attention")
        self.assertEqual(report["components"]["distiller"]["recent_auth_failures"], 0)
        self.assertNotIn("distillation_auth_failing", {issue["code"] for issue in report["issues"]})

    def test_configured_window_and_invalid_values(self):
        self.add_failure("old", "HTTP 401", 2)
        self.add_failure("recent", "HTTP 403", 1)
        with patch.dict(os.environ, {"AKB_AUTH_ALERT_WINDOW_HOURS": "1.5"}):
            status = distiller.collect_status()
        self.assertEqual(status["auth_alert_window_hours"], 1.5)
        self.assertEqual(status["recent_auth_failures"], 1)
        for value in ("", "invalid", "0", "-1", "nan", "inf"):
            with self.subTest(value=value), patch.dict(os.environ, {"AKB_AUTH_ALERT_WINDOW_HOURS": value}):
                status = distiller.collect_status()
                self.assertEqual(status["auth_alert_window_hours"], 24)
                self.assertEqual(status["recent_auth_failures"], 2)

    def test_worker_finally_leaves_another_pids_lock(self):
        distiller.atomic_write_json(self.queue_dir / "job.json", {
            "note": str(self.root / "job.md"),
            "not_before": 0,
        })
        other_pid = os.getpid() + 1

        def replace_lock_and_fail(key, settings):
            self.assertEqual(distiller._lock_pid(self.lock_path), os.getpid())
            self.lock_path.write_text(json.dumps({"pid": other_pid}), encoding="utf-8")
            raise RuntimeError("processing stopped")

        with patch.object(distiller, "process_entry", side_effect=replace_lock_and_fail):
            with self.assertRaisesRegex(RuntimeError, "processing stopped"):
                distiller.worker()
        self.assertEqual(distiller._lock_pid(self.lock_path), other_pid)

    def test_empty_or_unreadable_pid_has_a_sixty_second_grace_period(self):
        self.state.mkdir()
        now = time.time()
        for contents in (b"", b'{"pid": "unknown"}', b"\xff"):
            with self.subTest(contents=contents):
                self.lock_path.write_bytes(contents)
                os.utime(self.lock_path, (now - 30, now - 30))
                self.assertFalse(distiller.acquire_worker_lock(self.lock_path))
                self.assertEqual(self.lock_path.read_bytes(), contents)
                os.utime(self.lock_path, (now - 61, now - 61))
                with patch.dict(os.environ, {"AKB_DISTILLER_STALE_LOCK": "0"}):
                    self.assertFalse(distiller.acquire_worker_lock(self.lock_path))
                self.assertTrue(distiller.acquire_worker_lock(self.lock_path))
                self.assertEqual(distiller._lock_pid(self.lock_path), os.getpid())
                self.lock_path.unlink()

    def test_worker_reacquires_lock_and_processes_job_added_during_handoff(self):
        release = distiller._release_worker_lock
        added = False

        def release_and_add_job(path):
            nonlocal added
            release(path)
            self.assertFalse(path.exists())
            if not added:
                self.add_job()
                added = True

        def process_job(key, settings):
            self.assertEqual(distiller._lock_pid(self.lock_path), os.getpid())
            with distiller.queue_state_lock(settings):
                distiller._delete_job(settings, "queue", key)

        with patch.object(distiller, "_release_worker_lock", side_effect=release_and_add_job):
            with patch.object(distiller, "process_entry", side_effect=process_job) as process:
                self.assertEqual(distiller.worker(), 0)
        process.assert_called_once_with("late", self.settings)
        self.assertEqual(distiller.collect_status()["queue"], 0)
        self.assertFalse(self.lock_path.exists())

    def test_worker_yields_when_another_worker_wins_handoff(self):
        release = distiller._release_worker_lock
        other_pid = os.getpid() + 1

        def release_and_transfer(path):
            release(path)
            self.add_job()
            path.write_text(json.dumps({"pid": other_pid}), encoding="utf-8")

        with patch.object(distiller, "_release_worker_lock", side_effect=release_and_transfer):
            with patch.object(distiller, "_pid_alive", return_value=True):
                with patch.object(distiller, "process_entry") as process:
                    self.assertEqual(distiller.worker(), 0)
        process.assert_not_called()
        self.assertEqual(distiller._lock_pid(self.lock_path), other_pid)
        self.assertEqual(distiller.collect_status()["queue"], 1)

    def test_failing_auth_command_never_reads_config_fallback(self):
        command = str(self.root / "auth-helper")
        failed = subprocess.CompletedProcess([command], 1, stdout="", stderr="")
        with patch.object(distiller, "_api_key_from_cliproxy_config", return_value="sk-unused-test-key") as fallback:
            with patch.object(distiller.subprocess, "run", return_value=failed) as run:
                with self.assertRaisesRegex(distiller.DistillerError, "鉴权辅助脚本返回失败"):
                    distiller.auth_token({"auth_command": command})
            self.assertEqual(run.call_args.args[0], [command])
        fallback.assert_not_called()
