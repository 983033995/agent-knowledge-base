from __future__ import annotations

import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError, URLError

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import akb
import distiller
import operations


PRIMARY = "http://primary.invalid/v1/chat/completions"
BACKUP = "http://backup.invalid/v1/chat/completions"


class DistillerFailoverAndPruneTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.vault = self.root / "vault"
        self.vault.mkdir()
        self.state = self.root / "state"
        self.config = self.root / "test-settings.json"
        env = patch.dict(os.environ, {
            "AKB_CONFIG": str(self.root / "absent-akb.json"),
            "AKB_VAULT": str(self.vault),
            "AKB_NOTE_LOCK_DIR": str(self.root / "locks"),
            "AKB_STATE_DB": str(self.root / "state.sqlite3"),
            "AKB_DISTILLER_STATE_DIR": str(self.state),
            "AKB_DISTILLER_CONFIG": str(self.config),
            "AKB_DISTILLER_AUTOSTART": "0",
        }, clear=True)
        env.start()
        self.addCleanup(env.stop)
        self.settings = distiller.load_settings()

    def note(self, name, *, succeeded=False):
        note = self.vault / (name + ".md")
        body = f"Synthetic conversation: {name}\n"
        metadata = {"status": "distilled-no-value" if succeeded else "needs-distillation"}
        body_hash = distiller.input_hash(body)
        context_hash = distiller.input_context_hash(metadata)
        if succeeded:
            metadata.update(distilled_input_hash=body_hash, distilled_input_context_hash=context_hash)
        note.write_text(akb.render_frontmatter(metadata) + body, encoding="utf-8")
        return note, {"note": str(note), "input_hash": body_hash, "input_context_hash": context_hash}

    def legacy_job(self, key, entry, kind="failed"):
        distiller.atomic_write_json(self.state / kind / f"{key}.json", entry)

    def snapshot(self):
        return {path.relative_to(self.root): (path.read_bytes(), path.stat().st_mtime_ns)
                for path in self.root.rglob("*") if path.is_file()}

    def test_endpoint_precedence_normalization_and_deduplication(self):
        self.config.write_text(json.dumps({
            "endpoints": [" http://primary.invalid/v1 ", None, "", PRIMARY],
            "endpoint": "http://backup.invalid/v1",
        }), encoding="utf-8")
        self.assertEqual(distiller.load_settings()["endpoints"], [PRIMARY, BACKUP])
        with patch.dict(os.environ, {"AKB_DISTILLER_ENDPOINT": " http://single.invalid/v1 "}):
            settings = distiller.load_settings()
            self.assertEqual(settings["endpoint"], "http://single.invalid/v1/chat/completions")
            self.assertEqual(settings["endpoints"], [settings["endpoint"]])
            for raw in (json.dumps(["http://backup.invalid/v1", "", BACKUP, PRIMARY]),
                        f" http://backup.invalid/v1, ,{BACKUP},{PRIMARY} "):
                with self.subTest(raw=raw), patch.dict(os.environ, {"AKB_DISTILLER_ENDPOINTS": raw}):
                    settings = distiller.load_settings()
                    self.assertEqual(settings["endpoints"], [BACKUP, PRIMARY])
                    self.assertEqual(settings["endpoint"], BACKUP)

    def test_http_401_and_network_failure_switch_to_second_endpoint(self):
        note, _ = self.note("switch")
        settings = {**self.settings, "endpoint": PRIMARY, "endpoints": [PRIMARY, BACKUP]}
        result = {"keep": False, "title": "Synthetic result", "summary": "", "knowledge": [], "patterns": [],
                  "decisions": [], "gotchas": [], "next_steps": []}
        response = json.dumps({"choices": [{"message": {"content": json.dumps(result)}}]}).encode()
        for failure in (HTTPError(PRIMARY, 401, "Unauthorized", {}, io.BytesIO(b"")), URLError("offline")):
            with self.subTest(failure=failure), patch.object(distiller, "auth_token", return_value="test-token") as auth, \
                 patch.object(distiller, "urlopen", side_effect=[failure, io.BytesIO(response)]) as open_url, \
                 patch.object(distiller, "log_line") as log:
                self.assertEqual(distiller.request_model(note, settings), result)
                auth.assert_called_once_with(settings)
                self.assertEqual([call.args[0].full_url for call in open_url.call_args_list], [PRIMARY, BACKUP])
                log.assert_called_once()
                self.assertIn(PRIMARY, log.call_args.args[1])
                self.assertNotIn("test-token", log.call_args.args[1])

    def test_final_error_is_raised_and_single_endpoint_is_tried_once(self):
        note, _ = self.note("offline")
        settings = {**self.settings, "endpoint": PRIMARY, "endpoints": [PRIMARY, BACKUP]}
        final = HTTPError(BACKUP, 503, "Unavailable", {"Retry-After": "90"}, io.BytesIO(b"backend down"))
        with patch.object(distiller, "auth_token", return_value="test-token"), \
             patch.object(distiller, "log_line") as log, \
             patch.object(distiller, "urlopen", side_effect=[URLError("offline"), final]) as open_url:
            with self.assertRaisesRegex(distiller.DistillerError, "HTTP 503.*backend down") as raised:
                distiller.request_model(note, settings)
            self.assertEqual(raised.exception.retry_after, 90)
            self.assertEqual(open_url.call_count, 2)
            log.assert_called_once()

        for candidates, code in ((None, 401), ([PRIMARY], 503), ([PRIMARY, BACKUP], 429)):
            with self.subTest(candidates=candidates, code=code), \
                 patch.object(distiller, "auth_token", return_value="test-token"), \
                 patch.object(distiller, "urlopen", side_effect=HTTPError(PRIMARY, code, "failed", {}, io.BytesIO(b""))) as open_url:
                with self.assertRaisesRegex(distiller.DistillerError, f"HTTP {code}"):
                    distiller.request_model(note, {**settings, "endpoints": candidates})
                open_url.assert_called_once()

    def test_worker_state_and_runtime_report(self):
        with patch.dict(os.environ, {"AKB_DISTILLER_ENDPOINTS": f"{PRIMARY},{BACKUP}"}):
            self.assertEqual(distiller.collect_status()["worker_state"], "idle")
            _, entry = self.note("queued")
            self.legacy_job("entry", {**entry, "last_error": "HTTP 503"}, "queue")
            status = distiller.collect_status()
            expected = {"endpoints": [PRIMARY, BACKUP], "worker_mode": "on_demand",
                        "worker_state": "queued_without_worker", "last_error": ["HTTP 503"]}
            self.assertEqual({key: status[key] for key in expected}, expected)
            with patch.object(operations.memory_sources, "discover_sources", return_value=[]), \
                 patch.object(operations.memory_sync, "sync_status", return_value={"last_sync": None}), \
                 patch.object(operations.memory_sync, "_load_pending", return_value=None):
                runtime = operations.runtime_report()
            self.assertEqual({key: runtime["components"]["distiller"][key] for key in expected}, expected)
            self.assertIn("queued_without_worker", {issue["code"] for issue in runtime["issues"]})
            with patch.object(distiller, "_lock_pid", return_value=os.getpid()):
                self.assertEqual(distiller.collect_status()["worker_state"], "running")
                with patch.dict(os.environ, {"AKB_DISTILLER_ENABLED": "0"}):
                    self.assertEqual(distiller.collect_status()["worker_state"], "disabled")

    def test_note_filter_moves_only_matching_input_and_is_not_echoed(self):
        target, first = self.note("One-Target")
        _, second = self.note("another")
        self.legacy_job("first", first)
        self.legacy_job("second", second)
        before = self.snapshot()
        for cli, cmd in ((distiller.main, "retry-failed"), (akb.main, "distill-retry")):
            with self.subTest(cmd=cmd), contextlib.redirect_stdout(io.StringIO()) as output:
                self.assertEqual(cli([cmd, "--dry-run", "--note", " one-TARGET "]), 0)
                self.assertNotIn("one-TARGET", output.getvalue())
                preview = json.loads(output.getvalue())
                self.assertEqual(preview["selected_inputs"], 1)
                self.assertEqual(preview["skipped"]["filtered_out"], 1)
                self.assertTrue(preview["filters"]["note_contains"])
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(distiller.retry_failed(note_contains=" one-TARGET ")["moved"], 1)
        queued, failed, _ = distiller._read_queue_state(self.settings)
        self.assertEqual([job["note"] for _, job in queued], [str(target)])
        self.assertEqual(dict(failed), {"second": second})

    def test_note_filter_is_rechecked_under_lock(self):
        _, first = self.note("target")
        _, second = self.note("other")
        self.legacy_job("record", first)
        note_lock = distiller.note_lock

        @contextlib.contextmanager
        def swap_record(path):
            with note_lock(path):
                distiller._put_job(self.settings, "failed", "record", second)
                yield

        with patch.object(distiller, "note_lock", swap_record):
            result = distiller.retry_failed(note_contains="target")
        self.assertEqual(result["skipped"]["filtered_out"], 1)
        queued, failed, _ = distiller._read_queue_state(self.settings)
        self.assertEqual(queued, [])
        self.assertEqual(dict(failed), {"record": second})

    def test_prune_preview_is_read_only_and_apply_preserves_other_records(self):
        _, success = self.note("success", succeeded=True)
        _, current = self.note("current")
        kept = {"current": current, "legacy": {"note": success["note"]},
                "stale": {**success, "input_hash": "old"},
                "missing": {"note": str(self.vault / "missing.md")}}
        for key, entry in {**kept, "success": success}.items():
            self.legacy_job(key, entry)
        before = self.snapshot()
        for cli, cmd in ((distiller.main, "prune-failed"), (akb.main, "distill-prune")):
            with self.subTest(cmd=cmd), contextlib.redirect_stdout(io.StringIO()) as output:
                self.assertEqual(cli([cmd, "--dry-run"]), 0)
                preview = json.loads(output.getvalue())
                self.assertTrue(preview["dry_run"])
                self.assertEqual(preview["eligible_records"], 1)
                self.assertEqual(preview["pruned"], 0)
        self.assertEqual(self.snapshot(), before)
        self.assertFalse(distiller.queue_store(self.settings).db_path.exists())
        self.assertFalse((self.root / "locks").exists())

        applied = distiller.prune_failed()
        self.assertFalse(applied["dry_run"])
        self.assertEqual(applied["pruned"], 1)
        self.assertEqual(applied["skipped"], preview["skipped"])
        self.assertEqual(applied["failed"], len(kept))
        queued, failed, backend = distiller._read_queue_state(self.settings)
        self.assertEqual(backend, "sqlite")
        self.assertEqual(queued, [])
        self.assertEqual(dict(failed), kept)
        self.assertEqual(distiller.prune_failed(dry_run=True)["eligible_records"], 0)

    def test_prune_keeps_mutated_record_and_changed_note(self):
        changed_note, first = self.note("body-change", succeeded=True)
        changed_record, second = self.note("record-change", succeeded=True)
        self.legacy_job("body", first)
        self.legacy_job("record", second)
        note_lock = distiller.note_lock

        @contextlib.contextmanager
        def change_before_check(path):
            with note_lock(path):
                if path == changed_note.resolve():
                    path.write_text("changed body", encoding="utf-8")
                elif path == changed_record.resolve():
                    distiller._put_job(self.settings, "failed", "record", {**second, "last_error": "HTTP 403"})
                yield

        with patch.object(distiller, "note_lock", change_before_check):
            result = distiller.prune_failed()
        self.assertEqual(result["eligible_records"], 2)
        self.assertEqual(result["pruned"], 0)
        self.assertEqual(result["skipped"]["changed"], 1)
        self.assertEqual(result["skipped"]["stale"], 1)
        self.assertEqual(result["failed"], 2)


if __name__ == "__main__":
    unittest.main()
