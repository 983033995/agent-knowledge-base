from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import akb
import akb_schema
import memory_sync


class UnifiedIntegrationTests(unittest.TestCase):
    def test_five_client_sessions_sync_and_replay_without_models(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            home = root / "home"
            workspace = root / "project"
            workspace.mkdir()
            fixtures = {
                ".qoder/projects/p/q.jsonl": [
                    {"type": "workspace-directories", "directories": [str(workspace)]},
                    {"type": "user", "uuid": "q1", "message": {"role": "user", "content": "Qoder独特经验"}},
                ],
                ".codex/sessions/c.jsonl": [
                    {"type": "session_meta", "payload": {"id": "c1", "cwd": str(workspace)}},
                    {"type": "response_item", "payload": {"type": "message", "id": "c2", "role": "user", "content": "Codex独特经验"}},
                ],
                ".workbuddy/projects/p/w.jsonl": [
                    {"type": "message", "id": "w1", "cwd": str(workspace), "role": "user", "content": "WorkBuddy独特经验"},
                ],
                ".dsh/sessions/d/session.jsonl": [
                    {"type": "session", "id": "d1", "cwd": str(workspace)},
                    {"type": "user/message", "data": {"id": "d2", "source": {"kind": "user"}, "content": "DeepSeek独特经验"}},
                ],
                ".cursor/projects/p/agent-transcripts/s.jsonl": [
                    {"role": "user", "cwd": str(workspace), "message": {"content": "Cursor独特经验"}},
                ],
            }
            before = {}
            for relative, rows in fixtures.items():
                path = home / relative
                path.parent.mkdir(parents=True, exist_ok=True)
                text = "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows)
                path.write_text(text, encoding="utf-8")
                before[str(path)] = path.read_bytes()
            with patch.dict(os.environ, {
                "AKB_VAULT": str(root / "vault"),
                "AKB_SYNC_STATE_DIR": str(root / "sync"),
                "AKB_SEARCH_INDEX": str(root / "index.json"),
                "AKB_DISTILLER_AUTOSTART": "0",
            }):
                try:
                    first = memory_sync.sync_sources(home=home, kind="session", apply=True)
                    self.assertEqual(first["errors"], [])
                    self.assertEqual(first["stats"]["imported"], 5)
                    self.assertEqual(first["cloud_requests"], 0)
                    self.assertEqual(akb.search_notes("独特经验"), [])
                    self.assertEqual(len(akb.search_notes("独特经验", include_sessions=True, project=str(workspace))), 5)
                    second = memory_sync.sync_sources(home=home, kind="session", apply=True)
                    self.assertEqual(second["stats"]["unchanged"], 5)
                    self.assertEqual(memory_sync.sync_status()["by_source"], {"qoder": 1, "codex": 1, "workbuddy": 1, "deepseek": 1, "cursor": 1})
                finally:
                    akb._CONFIG_CACHE = None
                    akb._CONFIG_CACHE_KEY = None
                    akb._SEARCH_INDEX_MEM = None
                    akb._SEARCH_INDEX_MEM_KEY = None
            self.assertEqual(before, {path: Path(path).read_bytes() for path in before})

    def test_late_antigravity_full_transcript_is_reread(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            home = root / "home"
            logs = home / ".gemini/antigravity/brain/conv-late/.system_generated/logs"
            logs.mkdir(parents=True)
            transcript = logs / "transcript.jsonl"
            compact = {
                "step_index": 0, "type": "USER_INPUT", "source": "USER_EXPLICIT", "status": "DONE",
                "truncated_fields": ["content"],
                "content": "<USER_REQUEST>\nCOMPACT_QUESTION\n</USER_REQUEST>",
            }
            transcript.write_text(json.dumps(compact, ensure_ascii=False) + "\n", encoding="utf-8")
            config = root / "config.json"
            config.write_text(json.dumps({
                "vault_path": str(root / "vault"),
                "auto_discover_obsidian": False,
                "session_directory": "00-Inbox/_agent-sessions",
                "knowledge_directory": "10-技术笔记",
                "patterns_directory": "10-技术笔记/patterns",
                "decisions_directory": "10-技术笔记",
                "managed_directories": ["00-Inbox/_agent-sessions", "10-技术笔记"],
            }), encoding="utf-8")
            env = {
                "AKB_VAULT": str(root / "vault"),
                "AKB_CONFIG": str(config),
                "AKB_SYNC_STATE_DIR": str(root / "sync"),
                "AKB_STATE_DB": str(root / "state.sqlite3"),
                "AKB_SEARCH_INDEX": str(root / "index.json"),
                "AKB_DISTILLER_AUTOSTART": "0",
                "AKB_DISTILLER_CONFIG": str(root / "absent-distiller.json"),
            }
            with patch.dict(os.environ, env):
                akb._CONFIG_CACHE = None
                akb._CONFIG_CACHE_KEY = None
                try:
                    first = memory_sync.sync_sources(home=home, source="antigravity", kind="session", apply=True)
                    self.assertEqual(first["errors"], [])
                    self.assertEqual(first["stats"]["read_files"], 1)
                    vault_text = "\n".join(path.read_text(encoding="utf-8") for path in (root / "vault").rglob("*.md"))
                    self.assertIn("COMPACT_QUESTION", vault_text)
                    second = memory_sync.sync_sources(home=home, source="antigravity", kind="session", apply=True)
                    self.assertEqual(second["stats"].get("unchanged_files", 0), 1)
                    self.assertEqual(second["stats"].get("read_files", 0), 0)
                    full = {
                        "step_index": 0, "type": "USER_INPUT", "source": "USER_EXPLICIT", "status": "DONE",
                        "content": "<USER_REQUEST>\nFULL_QUESTION_LATE\n</USER_REQUEST>",
                    }
                    (logs / "transcript_full.jsonl").write_text(json.dumps(full, ensure_ascii=False) + "\n", encoding="utf-8")
                    third = memory_sync.sync_sources(home=home, source="antigravity", kind="session", apply=True)
                    self.assertEqual(third["errors"], [])
                    self.assertEqual(third["stats"].get("read_files", 0), 1)
                    self.assertEqual(third["stats"].get("unchanged_files", 0), 0)
                    vault_text = "\n".join(path.read_text(encoding="utf-8") for path in (root / "vault").rglob("*.md"))
                    self.assertIn("FULL_QUESTION_LATE", vault_text)
                finally:
                    akb._CONFIG_CACHE = None
                    akb._CONFIG_CACHE_KEY = None
                    akb._SEARCH_INDEX_MEM = None
                    akb._SEARCH_INDEX_MEM_KEY = None

    def test_new_management_tools_through_stdio(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            requests = [
                {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}},
                {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
                {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "memory_sync_status", "arguments": {}}},
            ]
            env = {**os.environ, "AKB_VAULT": str(root / "vault"), "AKB_SYNC_STATE_DIR": str(root / "sync"), "AKB_DISTILLER_AUTOSTART": "0"}
            completed = subprocess.run(
                [sys.executable, str(ROOT / "scripts/mcp_server.py")],
                input="".join(json.dumps(row) + "\n" for row in requests),
                text=True, capture_output=True, env=env, timeout=10, check=True,
            )
            responses = [json.loads(line) for line in completed.stdout.splitlines()]
            self.assertEqual(responses[0]["result"]["serverInfo"]["version"], akb_schema.PACKAGE_VERSION)
            names = {tool["name"] for tool in responses[1]["result"]["tools"]}
            self.assertEqual(len(names), 13)
            self.assertIn("memory_feedback", names)
            self.assertIn("memory_sync", names)
            result = json.loads(responses[2]["result"]["content"][0]["text"])
            self.assertEqual(result["records"], 0)
            self.assertFalse((root / "vault").exists())
            self.assertFalse((root / "sync").exists())

    def test_mcp_frame_and_tool_arguments_fail_cleanly(self) -> None:
        import io
        from io import BytesIO

        import mcp_server

        def frame(data: bytes):
            fake = type("FakeStdin", (), {"buffer": BytesIO(data)})()
            with patch.object(sys, "stdin", fake):
                return mcp_server.read_message()

        oversized = b"Content-Length: 999999999\r\n\r\n{}"
        with self.assertRaisesRegex(ValueError, "上限"):
            frame(oversized)
        with self.assertRaisesRegex(ValueError, "行数"):
            frame(b"Content-Length: 2\r\n" + (b"X-Pad: 1\r\n" * 70) + b"\r\n{}")
        with self.assertRaisesRegex(ValueError, "header"):
            frame(b"Content-Length: 2\r\nX-Pad: " + (b"a" * 20000) + b"\r\n\r\n{}")
        with self.assertRaisesRegex(ValueError, "无效"):
            frame(b"Content-Length: -5\r\n\r\n")
        with self.assertRaisesRegex(ValueError, "无效"):
            frame(b"Content-Length: nope\r\n\r\n")
        with self.assertRaisesRegex(ValueError, "UTF-8"):
            frame(b"Content-Length: 1\r\n\r\n\xff")

        stdout = io.StringIO()
        fake = type("FakeStdin", (), {"buffer": BytesIO(b"Content-Length: 1\r\n\r\n\xff")})()
        with patch.object(sys, "stdin", fake), patch("sys.stdout", stdout):
            self.assertEqual(mcp_server.main(), 0)
        self.assertIn("-32600", stdout.getvalue())

        with self.assertRaisesRegex(ValueError, "scope"):
            mcp_server.call_tool("memory_capture", {"title": "拒绝", "scope": "global"})
        with self.assertRaisesRegex(ValueError, "limit"):
            mcp_server.call_tool("memory_search", {"query": "x", "limit": "nope"})
        with self.assertRaisesRegex(ValueError, "limit"):
            mcp_server.call_tool("memory_neighbors", {"path": "note.md", "limit": 1.5})
        with self.assertRaisesRegex(ValueError, "sample_limit"):
            mcp_server.call_tool("memory_health", {"sample_limit": "bad"})


if __name__ == "__main__":
    unittest.main()
