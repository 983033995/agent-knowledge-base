from __future__ import annotations

import datetime as dt
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import operations
import distiller


class OperationsTests(unittest.TestCase):
    def report(self, sync=None, pending=False, failed=0, queue=0, worker=False):
        if sync is None:
            sync = {"last_sync": None, "by_source": {}, "records": 0}
        with patch.object(operations.memory_sources, "discover_sources", return_value=[]), patch.object(operations.memory_sync, "sync_status", return_value=sync), patch.object(operations.memory_sync, "_load_pending", return_value={} if pending else None), patch.object(operations.distiller, "collect_status", return_value={"failed": failed, "queue": queue, "worker_alive": worker}), patch.object(operations, "failure_audit_report", return_value={"status": "ok", "failed_total": failed, "counts": {}}):
            return operations.runtime_report()

    def test_never_synced_is_not_healthy(self):
        result = self.report()
        self.assertEqual(result["components"]["sync"]["state"], "never_synced")
        self.assertEqual(result["status"], "attention")
        self.assertEqual(result["cloud_requests"], 0)
        self.assertTrue(all(row["client_connection"] == "not_probed" for row in result["components"]["sources"].values()))

    def test_pending_recovery_has_priority_over_previous_success(self):
        result = self.report(sync={"last_sync": {"at": "2026-01-01T00:00:00+00:00", "stats": {}}, "by_source": {}}, pending=True)
        self.assertEqual(result["components"]["sync"]["state"], "pending_recovery")

    def test_partial_failures_are_explicit(self):
        result = self.report(sync={"last_sync": {"at": "2026-01-01T00:00:00+00:00", "stats": {"failed_files": 1}}, "by_source": {"qoder": 2}})
        self.assertEqual(result["components"]["sync"]["state"], "partial")
        self.assertEqual(result["components"]["sync"]["active_sources"], ["qoder"])

    def test_invalid_and_future_times_are_not_fresh_success(self):
        for timestamp, expected in [("bad", "invalid"), ((dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=1)).isoformat(), "future")]:
            result = self.report(sync={"last_sync": {"at": timestamp}, "by_source": {}})
            self.assertEqual(result["components"]["sync"]["timestamp_status"], expected)
            self.assertEqual(result["status"], "attention")

    def test_scoped_sync_cannot_claim_full_coverage(self):
        result = self.report(sync={"last_sync": {"at": "2026-01-01T00:00:00+00:00", "source": "qoder", "kind": "memory"}, "by_source": {"qoder": 2}})
        self.assertEqual(result["components"]["sync"]["state"], "scoped_sync")
        self.assertFalse(result["components"]["sync"]["coverage_verified"])
        self.assertEqual(result["status"], "attention")

    def test_malformed_last_sync_is_a_component_error(self):
        result = self.report(sync={"last_sync": "broken"})
        self.assertEqual(result["components"]["sync"]["state"], "error")
        result = self.report(sync={"last_sync": {"stats": "broken"}})
        self.assertEqual(result["components"]["sync"]["state"], "error")

    def test_queue_without_worker_and_historical_failures_are_distinct(self):
        result = self.report(failed=2, queue=1)
        codes = {issue["code"] for issue in result["issues"]}
        self.assertIn("distillation_failures_present", codes)
        self.assertIn("queued_without_worker", codes)

    def test_component_errors_do_not_leak_exception_content(self):
        with patch.object(operations.memory_sources, "discover_sources", side_effect=ValueError("secret")), patch.object(operations.memory_sync, "sync_status", side_effect=ValueError("secret")), patch.object(operations.distiller, "collect_status", side_effect=ValueError("secret")), patch.object(operations, "failure_audit_report", return_value={"status": "ok", "failed_total": 0, "counts": {}}):
            result = operations.runtime_report()
        self.assertEqual(result["status"], "error")
        self.assertNotIn("secret", str(result))

    def test_failure_audit_classifies_current_stale_legacy_and_unreadable_without_writes(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            vault = root / "vault"
            vault.mkdir()
            names = ("current", "stale", "legacy", "unreadable", "already")
            paths = {name: vault / f"{name}.md" for name in names}
            for name, path in paths.items():
                path.write_text(f"# {name}\n", encoding="utf-8")
            before = {path: path.read_bytes() for path in paths.values()}
            entries = [
                ("current", {"note": str(paths["current"]), "input_hash": "current-hash", "input_context_hash": "current-context"}),
                ("stale", {"note": str(paths["stale"]), "input_hash": "old-hash", "input_context_hash": "current-context"}),
                ("legacy", {"note": str(paths["legacy"])}),
                ("missing", {}),
                ("unreadable", {"note": str(paths["unreadable"])}),
                ("already", {"note": str(paths["already"]), "input_hash": "current-hash", "input_context_hash": "current-context"}),
                ("outside", {"note": str(root / "private.md")}),
            ]
            resolved = {
                "current": ((str(paths["current"]), "current-hash", "current-context"), ""),
                "stale": ((str(paths["stale"]), "current-hash", "current-context"), ""),
                "legacy": ((str(paths["legacy"]), "current-hash", "current-context"), ""),
                "unreadable": (None, "read_failed"),
                "already": (None, "already_succeeded"),
            }
            with patch.dict(os.environ, {"AKB_VAULT": str(vault), "AKB_DISTILLER_AUTOSTART": "0"}), patch.object(distiller, "load_settings", return_value={"state_dir": root / "state"}), patch.object(distiller, "_read_queue_state", return_value=([], entries, "sqlite")), patch.object(distiller, "_retry_input", side_effect=lambda item: resolved[Path(item["note"]).stem]):
                result = operations.failure_audit_report()
            self.assertEqual(result["status"], "ok")
            self.assertEqual(result["failed_total"], 7)
            self.assertEqual(result["classified_total"], 7)
            self.assertEqual(result["counts"], {
                "current": 1,
                "stale": 1,
                "legacy": 1,
                "missing": 1,
                "unreadable": 1,
                "already_succeeded": 1,
                "unsafe_path": 1,
                "changed_during_audit": 0,
            })
            self.assertEqual(result["current_by_error"], {"unknown": 1})
            self.assertEqual(before, {path: path.read_bytes() for path in paths.values()})
            self.assertEqual(set(root.iterdir()), {vault})

    def test_failure_audit_errors_are_not_reported_as_zero_and_are_redacted(self):
        with patch.object(distiller, "load_settings", side_effect=ValueError("secret transcript path")):
            result = operations.failure_audit_report()
        self.assertEqual(result["status"], "error")
        self.assertEqual(result["error_code"], "failed_ledger_unavailable")
        self.assertNotIn("secret", str(result))
        self.assertNotIn("failed_total", result)

    def test_failure_audit_empty_state_is_read_only(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            vault = root / "vault"
            vault.mkdir()
            state = root / "distiller-state"
            env = {
                "AKB_VAULT": str(vault),
                "AKB_STATE_DB": str(root / "state.sqlite3"),
                "AKB_DISTILLER_STATE_DIR": str(state),
                "AKB_DISTILLER_CONFIG": str(root / "missing-config.json"),
                "AKB_DISTILLER_AUTOSTART": "0",
            }
            with patch.dict(os.environ, env):
                result = operations.failure_audit_report()
            self.assertEqual(result["status"], "ok")
            self.assertEqual(result["failed_total"], 0)
            self.assertTrue(result["read_only"])
            self.assertEqual(set(root.iterdir()), {vault})

    def test_runtime_report_exposes_failure_audit_and_marks_unavailable_as_error(self):
        audit = {"status": "ok", "failed_total": 2, "counts": {"current": 1, "legacy": 1}}
        with patch.object(operations.memory_sources, "discover_sources", return_value=[]), patch.object(operations.memory_sync, "sync_status", return_value={"last_sync": None, "by_source": {}}), patch.object(operations.memory_sync, "_load_pending", return_value=None), patch.object(operations.distiller, "collect_status", return_value={"failed": 2, "queue": 0, "worker_alive": False}), patch.object(operations, "failure_audit_report", return_value=audit):
            result = operations.runtime_report()
        self.assertEqual(result["components"]["distiller"]["failure_audit"], audit)
        audit_error = {"status": "error", "error_code": "failed_ledger_unavailable"}
        with patch.object(operations.memory_sources, "discover_sources", return_value=[]), patch.object(operations.memory_sync, "sync_status", return_value={"last_sync": None, "by_source": {}}), patch.object(operations.memory_sync, "_load_pending", return_value=None), patch.object(operations.distiller, "collect_status", return_value={"failed": 0, "queue": 0, "worker_alive": False}), patch.object(operations, "failure_audit_report", return_value=audit_error):
            failed = operations.runtime_report()
        self.assertEqual(failed["status"], "error")
        self.assertIn("distillation_failure_audit_unavailable", {item["code"] for item in failed["issues"]})

    def test_retry_after_accepts_http_date_and_numeric_bounds(self):
        import time
        from email.message import Message
        from email.utils import formatdate
        from io import BytesIO
        from urllib.error import HTTPError

        future = formatdate(time.time() + 120, usegmt=True)
        headers = Message()
        headers["Retry-After"] = future
        body = BytesIO(b'{"error":{"message":"token=sk-supersecretvalue1234567890"}}')
        err = HTTPError("http://127.0.0.1/v1/chat/completions", 429, "Too Many Requests", headers, body)
        try:
            detail, retry_after = distiller._extract_http_error_detail(err)
        finally:
            err.close()
        self.assertIsNotNone(retry_after)
        self.assertGreater(retry_after, 30)
        self.assertLessEqual(retry_after, 1800)
        self.assertNotIn("sk-supersecretvalue1234567890", detail)

        headers = Message()
        headers["Retry-After"] = "Wed, 21 Oct 2015 07:28:00 GMT"
        past = HTTPError("http://127.0.0.1/v1/chat/completions", 429, "Too Many Requests", headers, BytesIO(b""))
        try:
            _, past_delay = distiller._extract_http_error_detail(past)
        finally:
            past.close()
        self.assertEqual(past_delay, 0.0)

        headers = Message()
        headers["Retry-After"] = "99999"
        huge = HTTPError("http://127.0.0.1/v1/chat/completions", 429, "Too Many Requests", headers, BytesIO(b""))
        try:
            _, huge_delay = distiller._extract_http_error_detail(huge)
        finally:
            huge.close()
        self.assertEqual(huge_delay, 1800.0)

    def test_log_rotation_lock_is_released_and_ignores_symlink(self):
        import threading

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            state = root / "state"
            env = {
                "AKB_DISTILLER_STATE_DIR": str(state),
                "AKB_DISTILLER_CONFIG": str(root / "absent.json"),
                "AKB_DISTILLER_AUTOSTART": "0",
                "AKB_DISTILLER_LOG_MAX_BYTES": "1024",
            }
            with patch.dict(os.environ, env):
                settings = distiller.load_settings()
                errors = []

                def write_lines():
                    try:
                        for _ in range(15):
                            distiller.log_line(settings, "concurrent-" + ("y" * 80))
                    except Exception as exc:
                        errors.append(exc)

                threads = [threading.Thread(target=write_lines) for _ in range(4)]
                for thread in threads:
                    thread.start()
                for thread in threads:
                    thread.join(timeout=10)
                self.assertTrue(all(not thread.is_alive() for thread in threads))
                self.assertEqual(errors, [])
                distiller.log_line(settings, "after-lock")
                current = (state / "distiller.log").read_text(encoding="utf-8")
                self.assertIn("after-lock", current)
                self.assertTrue((state / "distiller.log.lock").is_file())
                outside = root / "outside.log"
                outside.write_text("keep\n", encoding="utf-8")
                linked = state / "linked"
                linked.mkdir()
                escaped = linked / "distiller.log"
                escaped.symlink_to(outside)
                distiller.log_line({"state_dir": linked}, "should-not-escape")
                self.assertEqual(outside.read_text(encoding="utf-8"), "keep\n")

    def test_distilling_metadata_write_failure_backs_off_and_quarantines(self):
        import json
        import time

        import akb

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            vault = root / "vault"
            config = root / "config.json"
            config.write_text(json.dumps({
                "vault_path": str(vault),
                "auto_discover_obsidian": False,
                "session_directory": "00-Inbox/_agent-sessions",
                "knowledge_directory": "10-技术笔记",
                "patterns_directory": "10-技术笔记/patterns",
                "decisions_directory": "10-技术笔记",
                "managed_directories": ["00-Inbox/_agent-sessions", "10-技术笔记"],
            }), encoding="utf-8")
            env = {
                "AKB_CONFIG": str(config),
                "AKB_VAULT": str(vault),
                "AKB_STATE_DB": str(root / "state.sqlite3"),
                "AKB_SEARCH_INDEX": str(root / "index.json"),
                "AKB_DISTILLER_STATE_DIR": str(root / "distill"),
                "AKB_DISTILLER_CONFIG": str(root / "absent-distiller.json"),
                "AKB_DISTILLER_AUTOSTART": "0",
                "AKB_DISTILLER_ENABLED": "1",
                "AKB_DISTILLER_MAX_ATTEMPTS": "2",
            }
            with patch.dict(os.environ, env):
                akb._CONFIG_CACHE = None
                akb._CONFIG_CACHE_KEY = None
                try:
                    intake = akb.create_capture_intake(
                        source="codex", title="状态写失败", project="demo", raw_context="防死循环测试",
                    )
                    queued = distiller.enqueue(intake)
                    self.assertTrue(queued["queued"])
                    settings = distiller.load_settings()
                    with distiller.queue_store(settings).read() as tx:
                        job_key = tx.list_jobs(distiller.queue_namespace(settings), "queue")[0][0]
                    before = time.time()
                    with patch.object(distiller, "_write_note_metadata_unlocked", side_effect=OSError("disk error")):
                        self.assertFalse(distiller.process_entry(job_key, settings))
                        with distiller.queue_store(settings).read() as tx:
                            pending = tx.list_jobs(distiller.queue_namespace(settings), "queue")[0][1]
                        self.assertEqual(pending["attempts"], 1)
                        self.assertGreater(float(pending["not_before"]) - before, 1)
                        self.assertTrue(distiller.process_entry(job_key, settings))
                    status = distiller.collect_status()
                    self.assertEqual(status["queue"], 0)
                    self.assertEqual(status["failed"], 1)
                finally:
                    akb._CONFIG_CACHE = None
                    akb._CONFIG_CACHE_KEY = None


if __name__ == "__main__":
    unittest.main()
