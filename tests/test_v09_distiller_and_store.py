#!/usr/bin/env python3
from __future__ import annotations

import io
import json
import os
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch
from urllib.error import HTTPError, URLError

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import akb  # noqa: E402
import distiller  # noqa: E402
import history_batch  # noqa: E402
from state_store import StateStore  # noqa: E402


def _dead_pid() -> int:
    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    proc.wait(timeout=5)
    return proc.pid


class V09DistillerAndStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.vault = self.root / "vault"
        self.state = self.root / "state"
        self.env = patch.dict(
            os.environ,
            {
                "HOME": str(self.root),
                "AKB_CONFIG": str(ROOT / "config.example.json"),
                "AKB_VAULT": str(self.vault),
                "AKB_STATE_DB": str(self.state / "state.sqlite3"),
                "AKB_SYNC_STATE_DIR": str(self.root / "sync"),
                "AKB_SEARCH_INDEX": str(self.root / "index.sqlite3"),
                "AKB_NOTE_LOCK_DIR": str(self.root / "locks"),
                "AKB_DISTILLER_STATE_DIR": str(self.state),
                "AKB_DISTILLER_CONFIG": str(self.root / "absent-distiller.json"),
                "AKB_DISTILLER_ENABLED": "1",
                "AKB_DISTILLER_AUTOSTART": "0",
                "AKB_DISTILLER_MAX_ATTEMPTS": "3",
            },
            clear=True,
        )
        self.env.start()
        self.addCleanup(self.env.stop)
        akb._CONFIG_CACHE = None
        akb._CONFIG_CACHE_KEY = None
        self.addCleanup(setattr, akb, "_CONFIG_CACHE", None)
        self.addCleanup(setattr, akb, "_CONFIG_CACHE_KEY", None)
        akb.ensure_vault()

    def test_structured_status_code_prevents_false_transient_retries(self) -> None:
        for code in (400, 401, 403, 404, 422):
            with self.subTest(code=code):
                err = distiller.DistillerError(
                    f"CLIProxyAPI 返回 HTTP {code}：upstream timeout and missing api key",
                    status_code=code,
                    stage="http",
                )
                self.assertEqual(err.status_code, code)
                self.assertEqual(err.stage, "http")
                self.assertFalse(distiller.is_transient_error(err))

        for code in (408, 429, 500, 502, 503, 504):
            with self.subTest(code=code):
                err = distiller.DistillerError(
                    f"CLIProxyAPI 返回 HTTP {code}：bad gateway",
                    status_code=code,
                    stage="http",
                )
                self.assertTrue(distiller.is_transient_error(err))

        # Backwards-compatible fallback when status_code is None
        self.assertTrue(distiller.is_transient_error(distiller.DistillerError("Connection refused")))
        self.assertFalse(distiller.is_transient_error(distiller.DistillerError("结果格式无效", stage="response")))

    def test_request_model_sets_stage_and_status_code_and_401_timeout_fails_immediately(self) -> None:
        intake = akb.create_capture_intake(
            source="codex",
            title="鉴权失败不误判超时",
            project="demo",
            raw_context="验证 HTTP 401 含 timeout 文本不重试。",
        )
        distiller.enqueue(intake)
        settings = distiller.load_settings()
        with distiller.queue_store(settings).read() as tx:
            assert tx is not None
            job_key = tx.list_jobs(distiller.queue_namespace(settings), "queue")[0][0]

        http_401 = HTTPError(
            settings["endpoint"],
            401,
            "Unauthorized",
            {},
            io.BytesIO(b'{"error":{"message":"upstream auth verification timeout"}}'),
        )
        try:
            with patch.object(distiller, "auth_token", return_value="synthetic-token"), patch.object(
                distiller, "urlopen", side_effect=http_401
            ) as mocked_open:
                self.assertTrue(distiller.process_entry(job_key, settings))
                self.assertEqual(mocked_open.call_count, 1)
        finally:
            http_401.close()

        status = distiller.collect_status()
        self.assertEqual(status["queue"], 0)
        self.assertEqual(status["failed"], 1)
        metadata, _ = akb.read_note(intake)
        self.assertEqual(metadata["status"], "distillation-failed")

        # Verify stage tags across network and response failure paths
        with patch.object(distiller, "auth_token", return_value="synthetic-token"), patch.object(
            distiller, "urlopen", side_effect=URLError("network down")
        ):
            with self.assertRaises(distiller.DistillerError) as net_ctx:
                distiller.request_model(intake, settings)
            self.assertEqual(net_ctx.exception.stage, "network")
            self.assertIsNone(net_ctx.exception.status_code)

        with patch.object(distiller, "auth_token", return_value="synthetic-token"), patch.object(
            distiller, "urlopen", return_value=io.BytesIO(b"not-json")
        ):
            with self.assertRaises(distiller.DistillerError) as resp_ctx:
                distiller.request_model(intake, settings)
            self.assertEqual(resp_ctx.exception.stage, "response")
            self.assertIsNone(resp_ctx.exception.status_code)

    def test_history_batch_reclaims_dead_lock_and_preserves_environ(self) -> None:
        sessions_dir = self.root / "codex-sessions"
        sessions_dir.mkdir(parents=True, exist_ok=True)
        session_file = sessions_dir / "rollout-2026-01-01-11111111-2222-3333-4444-555555555555.jsonl"
        session_file.write_text(
            "\n".join(
                [
                    json.dumps({"payload": {"cwd": "/work/demo", "thread_name": "批处理测试", "source": "codex"}}),
                    json.dumps({"payload": {"type": "message", "role": "user", "content": "记录批处理经验"}}),
                    json.dumps({"payload": {"type": "message", "role": "assistant", "content": "已沉淀关键结论"}}),
                ]
            )
            + "\n",
            encoding="utf-8",
        )

        state_dir, _, lock_path = history_batch.state_paths()
        state_dir.mkdir(parents=True, exist_ok=True)
        dead = _dead_pid()
        lock_path.write_text(json.dumps({"pid": dead, "started_at": "2026-01-01T00:00:00+00:00"}), encoding="utf-8")

        # Dead PID lock should not report as running
        with patch("sys.stdout", new_callable=io.StringIO) as status_out:
            self.assertEqual(history_batch.batch_status(), 0)
        self.assertFalse(json.loads(status_out.getvalue())["running"])

        # Remove AKB_DISTILLER_AUTOSTART beforehand to test missing-key pop restoration
        os.environ.pop("AKB_DISTILLER_AUTOSTART", None)
        before_env = dict(os.environ)

        with patch.object(history_batch, "SESSION_ROOTS", (sessions_dir,)), patch.object(
            history_batch, "CODEX_ROOT", self.root / "codex-home"
        ), patch.object(distiller, "spawn_worker") as spawn_mock, patch(
            "sys.stdout", new_callable=io.StringIO
        ):
            rc = history_batch.run_batch(include_archived=False, project_filter="", batch_id="batch-dead-lock")

        self.assertEqual(rc, 0)
        spawn_mock.assert_called_once()
        self.assertFalse(lock_path.exists())
        self.assertEqual(dict(os.environ), before_env)
        self.assertNotIn("AKB_DISTILLER_AUTOSTART", os.environ)

        # Live PID lock must block run_batch and remain untouched
        live_payload = json.dumps({"pid": os.getpid(), "started_at": "2026-01-01T00:00:00+00:00"})
        lock_path.write_text(live_payload, encoding="utf-8")
        with patch("sys.stderr", new_callable=io.StringIO):
            self.assertEqual(
                history_batch.run_batch(include_archived=False, project_filter="", batch_id="batch-blocked"),
                2,
            )
        self.assertEqual(lock_path.read_text(encoding="utf-8"), live_payload)
        lock_path.unlink()

        # Corrupt >60s lock is reclaimed, and environ is restored even when run_batch raises
        lock_path.write_text("", encoding="utf-8")
        stale_ts = time.time() - 120
        os.utime(lock_path, (stale_ts, stale_ts))
        custom_env_before = dict(os.environ)
        with patch.object(history_batch, "migrate_manifest", side_effect=RuntimeError("boom")):
            with self.assertRaisesRegex(RuntimeError, "boom"):
                history_batch.run_batch(include_archived=False, project_filter="", batch_id="batch-err")
        self.assertFalse(lock_path.exists())
        self.assertEqual(dict(os.environ), custom_env_before)

    def test_concurrent_processes_reclaim_stale_lock_exclusively(self) -> None:
        lock_path = self.state / "history-batch" / "batch.lock"
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        dead = _dead_pid()
        lock_path.write_text(
            json.dumps({"pid": dead, "started_at": "2026-01-01T00:00:00+00:00"}),
            encoding="utf-8",
        )

        contender_code = (
            "import json, os, sys\n"
            "from pathlib import Path\n"
            "sys.path.insert(0, sys.argv[1])\n"
            "import distiller\n"
            "lock = Path(sys.argv[2])\n"
            "sys.stdout.write('ready\\n')\n"
            "sys.stdout.flush()\n"
            "sys.stdin.readline()\n"
            "acquired = distiller.acquire_worker_lock(lock)\n"
            "sys.stdout.write(json.dumps({'pid': os.getpid(), 'acquired': acquired}) + '\\n')\n"
            "sys.stdout.flush()\n"
            "sys.stdin.readline()\n"
            "if acquired:\n"
            "    distiller._release_worker_lock(lock)\n"
        )

        procs = []
        try:
            for _ in range(4):
                proc = subprocess.Popen(
                    [sys.executable, "-c", contender_code, str(ROOT / "scripts"), str(lock_path)],
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                )
                procs.append(proc)

            for proc in procs:
                assert proc.stdout is not None
                self.assertEqual(proc.stdout.readline().strip(), "ready")

            for proc in procs:
                assert proc.stdin is not None
                proc.stdin.write("go\n")
                proc.stdin.flush()

            outcomes = []
            for proc in procs:
                assert proc.stdout is not None
                line = proc.stdout.readline().strip()
                self.assertNotEqual(line, "")
                outcomes.append(json.loads(line))

            winners = [item for item in outcomes if item["acquired"]]
            losers = [item for item in outcomes if not item["acquired"]]
            self.assertEqual(len(winners), 1)
            self.assertEqual(len(losers), 3)
            self.assertEqual(distiller._lock_pid(lock_path), winners[0]["pid"])
        finally:
            for proc in procs:
                if proc.stdin and not proc.stdin.closed:
                    proc.stdin.close()
            for proc in procs:
                proc.wait(timeout=10)
                if proc.stdout:
                    proc.stdout.close()
                if proc.stderr:
                    proc.stderr.close()

        for proc in procs:
            self.assertEqual(proc.returncode, 0)
        self.assertFalse(lock_path.exists())

        # Also guard against external lock replacement mid-inspection
        dead_again = _dead_pid()
        lock_path.write_text(json.dumps({"pid": dead_again}), encoding="utf-8")
        live_replacement = json.dumps({"pid": os.getpid(), "started_at": "2026-01-02T00:00:00+00:00"})
        real_pid_alive = distiller._pid_alive

        def swap_lock_on_dead_check(pid: int) -> bool:
            if pid == dead_again:
                lock_path.write_text(live_replacement, encoding="utf-8")
                return False
            return real_pid_alive(pid)

        with patch.object(distiller, "_pid_alive", side_effect=swap_lock_on_dead_check):
            self.assertFalse(distiller.acquire_worker_lock(lock_path))
        self.assertEqual(lock_path.read_text(encoding="utf-8"), live_replacement)
        lock_path.unlink()

    def test_state_store_tightens_broad_database_permissions_to_0600(self) -> None:
        db_path = self.root / "perm-test" / "state.sqlite3"
        store = StateStore(db_path)
        with store.transaction() as tx:
            tx.put_document("ns", "k", {"ok": True})
        self.assertEqual(stat.S_IMODE(db_path.stat().st_mode), 0o600)

        # Read-only connections (e.g. read() / failure-audit) must NOT chmod 0644 files
        os.chmod(db_path, 0o644)
        self.assertEqual(stat.S_IMODE(db_path.stat().st_mode), 0o644)
        with patch("state_store.os.chmod", wraps=os.chmod) as chmod_spy:
            with store.read() as tx:
                assert tx is not None
                self.assertEqual(tx.get_document("ns", "k"), {"ok": True})
            chmod_spy.assert_not_called()
        self.assertEqual(stat.S_IMODE(db_path.stat().st_mode), 0o644)

        # Writable transaction() automatically tightens 0644 / 0666 back to 0600
        with store.transaction() as tx:
            self.assertEqual(tx.get_document("ns", "k"), {"ok": True})
        self.assertEqual(stat.S_IMODE(db_path.stat().st_mode), 0o600)

        os.chmod(db_path, 0o666)
        with store.transaction() as tx:
            tx.put_document("ns", "k2", {"ok": 2})
        self.assertEqual(stat.S_IMODE(db_path.stat().st_mode), 0o600)

        # Symlink target permissions must never be altered and symlink db is rejected
        real_target = self.root / "perm-test" / "target.sqlite3"
        real_target.write_bytes(db_path.read_bytes())
        os.chmod(real_target, 0o644)
        symlink_db = self.root / "perm-test" / "link.sqlite3"
        symlink_db.symlink_to(real_target)
        with self.assertRaisesRegex(ValueError, "软链接"):
            with StateStore(symlink_db).read():
                pass
        self.assertEqual(stat.S_IMODE(real_target.stat().st_mode), 0o644)

    def test_log_files_enforce_0600_permissions(self) -> None:
        settings = distiller.load_settings()
        log_path = Path(settings["state_dir"]) / "distiller.log"
        log_path.parent.mkdir(parents=True, exist_ok=True)
        log_path.write_text("legacy line\n", encoding="utf-8")
        os.chmod(log_path, 0o644)

        distiller.log_line(settings, " tighten distiller log ")
        self.assertEqual(stat.S_IMODE(log_path.stat().st_mode), 0o600)

        # First rotation of a legacy broad-permission log must leave .1 at 0600 too
        log_path.write_text("x" * 1200 + "\n", encoding="utf-8")
        os.chmod(log_path, 0o644)
        rotated_first = log_path.with_name("distiller.log.1")
        with patch.dict(os.environ, {"AKB_DISTILLER_LOG_MAX_BYTES": "1024"}):
            distiller.log_line(settings, "rotate tight")
        self.assertTrue(rotated_first.exists())
        self.assertEqual(stat.S_IMODE(rotated_first.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(log_path.stat().st_mode), 0o600)

        worker_log = Path(settings["state_dir"]) / "distiller-worker.log"
        worker_log.write_bytes(b"legacy worker\n")
        os.chmod(worker_log, 0o644)
        handle = distiller._open_worker_output(Path(settings["state_dir"]))
        self.assertIsNotNone(handle)
        assert handle is not None
        handle.close()
        self.assertEqual(stat.S_IMODE(worker_log.stat().st_mode), 0o600)

    def test_prepare_output_passes_include_maintenance_template_false_when_supported(self) -> None:
        intake = akb.create_capture_intake(
            source="codex",
            title="无空模板直出",
            project="demo",
            raw_context="测试 capture_note 支持 include_maintenance_template=False 的分支。",
        )
        metadata, body = akb.read_note(intake)
        source_hash = distiller.input_hash(body)
        observed_flags: list[bool] = []
        real_capture = akb.capture_note

        def capture_with_flag(
            *,
            include_maintenance_template: bool = True,
            **kwargs: Any,
        ) -> Path:
            observed_flags.append(include_maintenance_template)
            created = real_capture(**kwargs)
            if not include_maintenance_template:
                meta, raw_body = akb.read_note(created)
                cleaned = "\n".join(
                    line
                    for line in raw_body.splitlines()
                    if line.strip() not in {"## 维护提示", "- 适用条件：", "- 验证方式：", "- 关联项目或会话："}
                )
                akb.atomic_write_text(created, akb.render_frontmatter(meta) + cleaned.strip() + "\n")
            return created

        result = {
            "keep": True,
            "title": "直出产物标题",
            "summary": "直出产物摘要",
            "knowledge": ["第一条可复用知识"],
            "patterns": [],
            "decisions": [],
            "gotchas": [],
            "next_steps": [],
        }
        with patch.object(distiller, "capture_note", capture_with_flag):
            outputs = distiller.distilled_notes(
                intake,
                result,
                distiller.load_settings(),
                input_metadata=metadata,
                source_hash=source_hash,
            )

        self.assertEqual(observed_flags, [False])
        self.assertEqual(len(outputs), 1)
        out_meta, out_body = akb.read_note(outputs[0])
        self.assertTrue(distiller._managed_output_is_pristine(out_meta, out_body, source_hash=source_hash))
        self.assertIn("## 维护提示", out_body)
        self.assertIn("00-Inbox/_agent-sessions/", out_body)
        self.assertIn("未经独立验证（model-extracted）", out_body)
        self.assertNotIn("- 适用条件：", out_body)
        self.assertNotIn("- 验证方式：", out_body)


if __name__ == "__main__":
    unittest.main()
