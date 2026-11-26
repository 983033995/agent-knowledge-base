"""Wave 1 hook, search-index, and MCP watchdog contracts."""
from __future__ import annotations

import io
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import lifecycle_hook
import mcp_server
import search_index


_ENV_KEYS = (
    "AKB_HOOK_FAST_RECALL",
    "AKB_INDEX_NEEDS_WARMUP",
    "AKB_DISTILLER_AUTOSTART",
    "AKB_MCP_WATCHDOG_SECONDS",
    "AKB_MCP_IDLE_TIMEOUT_SECONDS",
)


class _IsolatedEnvCase(unittest.TestCase):
    def setUp(self) -> None:
        self._saved_env = {key: os.environ.get(key) for key in _ENV_KEYS}
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.addCleanup(self._restore_env)

    def _restore_env(self) -> None:
        for key, value in self._saved_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def _sync_index(vault: Path, base: Path, paths: list[Path] | None = None):
    return search_index.sync_index(
        vault=vault,
        base_index_path=base,
        paths=paths or [],
        read_note_fn=lambda path: ({}, ""),
        redact_value_fn=lambda value: value,
        redact_text_fn=lambda text: text,
        note_title_fn=lambda path, metadata: path.stem,
        note_text_fn=lambda path, metadata, body: body,
        clean_excerpt_fn=lambda text, limit: text[:limit],
        wikilink_targets_fn=lambda body: [],
        atomic_write_fn=lambda path, content: path.write_text(content, encoding="utf-8"),
        now_iso="2026-11-26T00:00:00+00:00",
    )


class HookStdinAndFastRecallTests(_IsolatedEnvCase):
    def test_stdin_over_1mib_is_rejected_without_leaking_payload(self) -> None:
        secret = "SUPER_SECRET_HOOK_PAYLOAD"
        payload = secret + ("x" * (1048576 - len(secret) + 8))
        self.assertGreater(len(payload), 1048576)
        env = {**os.environ, "AKB_DISTILLER_AUTOSTART": "0", "PYTHONDONTWRITEBYTECODE": "1"}
        result = subprocess.run(
            [sys.executable, "-B", str(ROOT / "scripts/lifecycle_hook.py"), "qoder", "start"],
            input=payload,
            text=True,
            capture_output=True,
            env=env,
            timeout=10,
        )
        self.assertEqual(result.returncode, 0)
        self.assertEqual(result.stdout, "")
        self.assertNotIn(secret, result.stderr)
        self.assertNotIn(secret, result.stdout)
        self.assertIn("exceeds size limit", result.stderr)

    def test_antigravity_oversize_stdin_emits_empty_object(self) -> None:
        secret = "SUPER_SECRET_ANTIGRAVITY_PAYLOAD"
        payload = secret + ("y" * (1048576 - len(secret) + 8))
        env = {**os.environ, "AKB_DISTILLER_AUTOSTART": "0", "PYTHONDONTWRITEBYTECODE": "1"}
        result = subprocess.run(
            [sys.executable, "-B", str(ROOT / "scripts/lifecycle_hook.py"), "antigravity", "start"],
            input=payload,
            text=True,
            capture_output=True,
            env=env,
            timeout=10,
        )
        self.assertEqual(result.returncode, 0)
        self.assertEqual(result.stdout.strip(), "{}")
        self.assertNotIn(secret, result.stderr)
        self.assertNotIn(secret, result.stdout)
        self.assertIn("exceeds size limit", result.stderr)

    def test_start_sets_fast_recall_only_around_recall(self) -> None:
        seen = {}

        def recall(cwd, query="", allow_global=False):
            seen["flag"] = os.environ.get("AKB_HOOK_FAST_RECALL")
            seen["during_previous"] = True
            return "context"

        os.environ.pop("AKB_HOOK_FAST_RECALL", None)
        workspace = self.root / "project"
        workspace.mkdir()
        with patch.object(lifecycle_hook.lifecycle, "recall", side_effect=recall):
            output = lifecycle_hook.run("qoder", "start", {"cwd": str(workspace)})
        self.assertEqual(seen["flag"], "1")
        self.assertNotIn("AKB_HOOK_FAST_RECALL", os.environ)
        self.assertEqual(output["hookSpecificOutput"]["additionalContext"], "context")

    def test_fast_recall_restores_previous_value(self) -> None:
        seen = {}

        def recall(cwd, query="", allow_global=False):
            seen["flag"] = os.environ.get("AKB_HOOK_FAST_RECALL")
            return ""

        os.environ["AKB_HOOK_FAST_RECALL"] = "kept"
        workspace = self.root / "project"
        workspace.mkdir()
        with patch.object(lifecycle_hook.lifecycle, "recall", side_effect=recall):
            self.assertIsNone(lifecycle_hook.run("cursor", "start", {"cwd": str(workspace)}))
        self.assertEqual(seen["flag"], "1")
        self.assertEqual(os.environ.get("AKB_HOOK_FAST_RECALL"), "kept")

    def test_empty_context_spawns_background_warmup_without_fast_flag(self) -> None:
        os.environ["AKB_INDEX_NEEDS_WARMUP"] = "1"
        os.environ["AKB_DISTILLER_AUTOSTART"] = "1"
        os.environ["AKB_HOOK_FAST_RECALL"] = "inherited"
        workspace = self.root / "project"
        workspace.mkdir()
        with patch.object(lifecycle_hook.lifecycle, "recall", return_value=""), patch(
            "lifecycle_hook.subprocess.Popen"
        ) as popen:
            self.assertIsNone(lifecycle_hook.run("cursor", "start", {"cwd": str(workspace)}))
        popen.assert_called_once()
        command = popen.call_args.args[0]
        self.assertEqual(command[0], sys.executable)
        self.assertTrue(str(command[1]).endswith("akb.py"))
        self.assertEqual(command[2:], ["search", "", "--limit", "1"])
        kwargs = popen.call_args.kwargs
        self.assertIs(kwargs["stdin"], subprocess.DEVNULL)
        self.assertIs(kwargs["stdout"], subprocess.DEVNULL)
        self.assertIs(kwargs["stderr"], subprocess.DEVNULL)
        self.assertTrue(kwargs["start_new_session"])
        self.assertNotIn("AKB_HOOK_FAST_RECALL", kwargs["env"])
        self.assertNotIn("AKB_INDEX_NEEDS_WARMUP", os.environ)
        self.assertEqual(os.environ.get("AKB_HOOK_FAST_RECALL"), "inherited")

    def test_warmup_skipped_when_autostart_disabled_or_context_present(self) -> None:
        workspace = self.root / "project"
        workspace.mkdir()
        os.environ["AKB_INDEX_NEEDS_WARMUP"] = "1"
        for disabled in ("0", "false", "no"):
            os.environ["AKB_DISTILLER_AUTOSTART"] = disabled
            with patch.object(lifecycle_hook.lifecycle, "recall", return_value=""), patch(
                "lifecycle_hook.subprocess.Popen"
            ) as popen:
                lifecycle_hook.run("qoder", "start", {"cwd": str(workspace)})
            popen.assert_not_called()
        os.environ["AKB_DISTILLER_AUTOSTART"] = "1"
        with patch.object(lifecycle_hook.lifecycle, "recall", return_value="kept"), patch(
            "lifecycle_hook.subprocess.Popen"
        ) as popen:
            lifecycle_hook.run("qoder", "start", {"cwd": str(workspace)})
        popen.assert_not_called()
        self.assertEqual(os.environ.get("AKB_INDEX_NEEDS_WARMUP"), "1")


class SearchIndexFastRecallTests(_IsolatedEnvCase):
    def test_connect_uses_short_busy_timeout(self) -> None:
        db_path = self.root / "busy.sqlite3"
        conn = search_index._open_index_db(db_path, writable=True)
        self.addCleanup(conn.close)
        self.assertEqual(conn.execute("PRAGMA busy_timeout").fetchone()[0], 250)

    def test_missing_index_does_not_rebuild_under_fast_recall(self) -> None:
        vault = self.root / "vault"
        vault.mkdir()
        base = self.root / "index.sqlite3"
        os.environ["AKB_HOOK_FAST_RECALL"] = "1"
        os.environ.pop("AKB_INDEX_NEEDS_WARMUP", None)
        with patch.object(search_index, "_ensure_schema", side_effect=AssertionError("full rebuild")):
            with self.assertRaises(search_index.SearchIndexUnavailableError) as caught:
                _sync_index(vault, base)
        self.assertIsInstance(caught.exception, ValueError)
        self.assertEqual(str(caught.exception), "index warmup required")
        self.assertEqual(os.environ.get("AKB_INDEX_NEEDS_WARMUP"), "1")
        self.assertFalse(base.exists())
        self.assertFalse(base.with_name(base.name + ".lock").exists())

    def test_stale_schema_does_not_rebuild_under_fast_recall(self) -> None:
        vault = self.root / "vault"
        vault.mkdir()
        base = self.root / "index.sqlite3"
        conn = sqlite3.connect(base)
        conn.execute("PRAGMA user_version=2")
        conn.execute("CREATE TABLE notes (id INTEGER PRIMARY KEY, relative TEXT)")
        conn.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        conn.execute("INSERT INTO meta VALUES ('fts5_enabled', '0')")
        conn.execute("INSERT INTO meta VALUES ('vault', ?)", (str(vault),))
        conn.commit()
        conn.close()
        os.environ["AKB_HOOK_FAST_RECALL"] = "1"
        os.environ.pop("AKB_INDEX_NEEDS_WARMUP", None)
        with patch.object(search_index, "_ensure_schema", side_effect=AssertionError("full rebuild")):
            with self.assertRaises(search_index.SearchIndexUnavailableError) as caught:
                _sync_index(vault, base)
        self.assertEqual(str(caught.exception), "index warmup required")
        self.assertEqual(os.environ.get("AKB_INDEX_NEEDS_WARMUP"), "1")
        check = sqlite3.connect(base)
        self.addCleanup(check.close)
        self.assertEqual(check.execute("PRAGMA user_version").fetchone()[0], 2)
        self.assertIsNotNone(
            check.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='notes'").fetchone()
        )

    def test_busy_lock_returns_readable_index_without_writing(self) -> None:
        import fcntl

        vault = self.root / "vault"
        vault.mkdir()
        base = self.root / "index.sqlite3"
        os.environ.pop("AKB_HOOK_FAST_RECALL", None)
        db_path, _fts5 = _sync_index(vault, base)
        before = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        version = before.execute("PRAGMA user_version").fetchone()[0]
        note_count = before.execute("SELECT COUNT(*) FROM notes").fetchone()[0]
        before.close()
        lock_path = db_path.with_name(db_path.name + ".lock")
        fd = os.open(lock_path, os.O_RDWR)
        self.addCleanup(os.close, fd)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        os.environ["AKB_HOOK_FAST_RECALL"] = "1"
        os.environ.pop("AKB_INDEX_NEEDS_WARMUP", None)
        with patch.object(search_index, "_ensure_schema", side_effect=AssertionError("full rebuild")):
            returned, _returned_fts = _sync_index(vault, base)
        self.assertEqual(returned, db_path)
        self.assertNotIn("AKB_INDEX_NEEDS_WARMUP", os.environ)
        after = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        self.addCleanup(after.close)
        self.assertEqual(after.execute("PRAGMA user_version").fetchone()[0], version)
        self.assertEqual(after.execute("SELECT COUNT(*) FROM notes").fetchone()[0], note_count)

    def test_fast_recall_off_still_creates_missing_index(self) -> None:
        vault = self.root / "vault"
        vault.mkdir()
        base = self.root / "index.sqlite3"
        os.environ.pop("AKB_HOOK_FAST_RECALL", None)
        db_path, _fts5 = _sync_index(vault, base)
        self.assertTrue(db_path.is_file())
        conn = sqlite3.connect(db_path)
        self.addCleanup(conn.close)
        self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], search_index.INDEX_SCHEMA_VERSION)


class McpWatchdogTests(_IsolatedEnvCase):
    def test_bytesio_read_message_stays_compatible(self) -> None:
        payload = json.dumps({"jsonrpc": "2.0", "id": 7, "method": "ping"}).encode("utf-8") + b"\n"
        message = mcp_server.read_message(stream=io.BytesIO(payload), initial_ppid=1)
        self.assertEqual(message["method"], "ping")
        self.assertEqual(message["id"], 7)
        framed = b"Content-Length: 2\r\n\r\n{}"
        self.assertEqual(mcp_server.read_message(stream=io.BytesIO(framed), initial_ppid=1), {})

    def test_real_pipe_exits_when_parent_pid_changes_to_init(self) -> None:
        read_fd, write_fd = os.pipe()
        self.addCleanup(lambda: os.close(write_fd) if write_fd >= 0 else None)
        stream = os.fdopen(read_fd, "rb", buffering=0)
        self.addCleanup(stream.close)
        os.environ["AKB_MCP_WATCHDOG_SECONDS"] = "0.05"
        os.environ["AKB_MCP_IDLE_TIMEOUT_SECONDS"] = "0"
        started = time.monotonic()
        with patch("mcp_server.os.getppid", return_value=1):
            message = mcp_server.read_message(stream=stream, initial_ppid=4321)
        elapsed = time.monotonic() - started
        self.assertIsNone(message)
        self.assertLess(elapsed, 2.0)

    def test_idle_timeout_returns_without_parent_exit(self) -> None:
        read_fd, write_fd = os.pipe()
        self.addCleanup(lambda: os.close(write_fd))
        stream = os.fdopen(read_fd, "rb", buffering=0)
        self.addCleanup(stream.close)
        os.environ["AKB_MCP_WATCHDOG_SECONDS"] = "0.05"
        os.environ["AKB_MCP_IDLE_TIMEOUT_SECONDS"] = "0.12"
        started = time.monotonic()
        message = mcp_server.read_message(stream=stream, initial_ppid=os.getppid())
        elapsed = time.monotonic() - started
        self.assertIsNone(message)
        self.assertGreaterEqual(elapsed, 0.10)
        self.assertLess(elapsed, 2.0)

    def test_orphaned_pipe_child_exits_after_parent(self) -> None:
        read_fd, write_fd = os.pipe()
        self.addCleanup(lambda: os.close(write_fd))
        pidfile = self.root / "mcp.pid"
        ready = self.root / "mcp.ready"
        stderr_path = self.root / "mcp.stderr"
        script = str(ROOT / "scripts/mcp_server.py")
        helper = r"""
import os, subprocess, sys, time
from pathlib import Path
read_fd = int(sys.argv[1])
pidfile, ready, stderr_path, script = sys.argv[2:]
err = open(stderr_path, "wb")
env = os.environ.copy()
env["AKB_MCP_WATCHDOG_SECONDS"] = "0.05"
env["AKB_MCP_IDLE_TIMEOUT_SECONDS"] = "0"
env["AKB_DISTILLER_AUTOSTART"] = "0"
env["PYTHONDONTWRITEBYTECODE"] = "1"
proc = subprocess.Popen(
    [sys.executable, "-B", script],
    stdin=read_fd,
    stdout=subprocess.DEVNULL,
    stderr=err,
    env=env,
    pass_fds=(read_fd,),
)
Path(pidfile).write_text(str(proc.pid), encoding="utf-8")
deadline = time.time() + 5
while time.time() < deadline:
    try:
        out = subprocess.check_output(["ps", "-o", "ppid=", "-p", str(proc.pid)], text=True)
    except subprocess.CalledProcessError:
        out = ""
    if out.strip() == str(os.getpid()):
        Path(ready).write_text("ready", encoding="utf-8")
        time.sleep(0.6)
        os._exit(0)
    time.sleep(0.05)
os._exit(1)
"""
        env = {
            **os.environ,
            "AKB_CONFIG": str(ROOT / "config.example.json"),
            "AKB_VAULT": str(self.root / "vault"),
            "AKB_STATE_DB": str(self.root / "state.sqlite3"),
            "AKB_SEARCH_INDEX": str(self.root / "index.json"),
            "AKB_SYNC_STATE_DIR": str(self.root / "sync"),
            "AKB_DISTILLER_STATE_DIR": str(self.root / "distill"),
            "AKB_DISTILLER_AUTOSTART": "0",
            "PYTHONDONTWRITEBYTECODE": "1",
        }
        helper_proc = subprocess.Popen(
            [sys.executable, "-B", "-c", helper, str(read_fd), str(pidfile), str(ready), str(stderr_path), script],
            pass_fds=(read_fd,),
            env=env,
        )
        os.close(read_fd)
        deadline = time.time() + 5
        while time.time() < deadline and not ready.exists():
            if helper_proc.poll() is not None:
                break
            time.sleep(0.05)
        self.assertTrue(ready.is_file(), stderr_path.read_text(encoding="utf-8", errors="replace") if stderr_path.exists() else "mcp never became a child")
        mcp_pid = int(pidfile.read_text(encoding="utf-8"))
        os.kill(mcp_pid, 0)
        helper_proc.wait(timeout=5)
        exited = False
        deadline = time.time() + 3
        while time.time() < deadline:
            try:
                os.kill(mcp_pid, 0)
            except OSError:
                exited = True
                break
            time.sleep(0.05)
        if not exited:
            try:
                ppid = subprocess.check_output(["ps", "-o", "ppid=", "-p", str(mcp_pid)], text=True).strip()
            except subprocess.CalledProcessError:
                ppid = "gone"
            os.kill(mcp_pid, 9)
            detail = stderr_path.read_text(encoding="utf-8", errors="replace") if stderr_path.exists() else ""
            self.fail(f"orphaned mcp stayed alive ppid={ppid} stderr={detail}")
        self.assertTrue(exited)


if __name__ == "__main__":
    unittest.main()
