from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))

import akb
import akb_schema
import lifecycle
import mcp_server
import search_index
from state_store import StateStore


class RecallAndFeedbackTests(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.vault = self.root / "vault"
        self.project = self.root / "checkout"
        self.state = self.root / "state.sqlite3"
        env = {key: value for key, value in os.environ.items() if not key.startswith("AKB_")}
        env.update({
            "AKB_CONFIG": str(SCRIPTS.parent / "config.example.json"),
            "AKB_VAULT": str(self.vault),
            "AKB_SEARCH_INDEX": str(self.root / "index.sqlite3"),
            "AKB_STATE_DB": str(self.state),
            "AKB_DISTILLER_CONFIG": str(self.root / "absent.json"),
            "AKB_SYNC_STATE_DIR": str(self.root / "sync"),
            "AKB_NOTE_LOCK_DIR": str(self.root / "locks"),
        })
        env_patch = patch.dict(os.environ, env, clear=True)
        env_patch.start()
        self.addCleanup(env_patch.stop)

    def note(self, name: str, body: str = "searchneedle", **metadata) -> Path:
        return akb.write_note(
            akb.knowledge_directory(), name + ".md",
            {"type": "knowledge", "title": name, **metadata}, body,
        )

    def project_note(self, name: str, body: str = "searchneedle", **metadata) -> Path:
        return self.note(name, body, project=self.project.name, project_path=str(self.project),
                         scope="project", **metadata)

    def cli(self, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, "-B", str(SCRIPTS / "akb.py"), *args],
            capture_output=True, text=True, timeout=10, check=True,
        )

    def test_fast_recall_never_reads_markdown_when_index_is_cold(self) -> None:
        self.project_note("cold")
        with patch.dict(os.environ, {"AKB_HOOK_FAST_RECALL": "1"}):
            with patch.object(akb, "read_note", side_effect=AssertionError("unexpected scan")):
                self.assertEqual(lifecycle.recall(str(self.project)), "")
            self.assertEqual(os.environ.get("AKB_INDEX_NEEDS_WARMUP"), "1")
            self.assertFalse((self.root / "index.sqlite3").exists())
        self.assertIn("cold", lifecycle.recall(str(self.project)))

    def test_reference_lookup_falls_back_after_index_value_error(self) -> None:
        path = self.note("known", title="A distinctive alias")
        with patch.object(search_index, "lookup_reference_candidates", side_effect=ValueError("bad index")):
            self.assertEqual(akb.resolve_note_reference("A distinctive alias"), path)

    def test_fast_recall_skips_markdown_for_unavailable_index(self) -> None:
        note = self.project_note("unavailable")
        index_target = self.root / "unreadable.txt"
        index_target.write_text("not an index", encoding="utf-8")
        akb.search_index_path().symlink_to(index_target)
        with patch.dict(os.environ, {"AKB_HOOK_FAST_RECALL": "1"}):
            with patch.object(akb, "read_note", side_effect=AssertionError("unexpected scan")):
                self.assertEqual(lifecycle.recall(str(self.project)), "")
        self.assertEqual([row["path"] for row in akb.search_notes("searchneedle")], [note])
        self.assertEqual(index_target.read_text(encoding="utf-8"), "not an index")

    def test_fast_recall_preflight_gates_cold_index_before_vault_walk(self) -> None:
        self.project_note("cold-walk")
        os.environ.pop("AKB_INDEX_NEEDS_WARMUP", None)
        with patch.dict(os.environ, {"AKB_HOOK_FAST_RECALL": "1"}):
            with patch.object(akb, "iter_scoped_notes", side_effect=AssertionError("walked vault")):
                self.assertEqual(akb.search_notes("searchneedle", str(self.project)), [])
            self.assertEqual(os.environ.get("AKB_INDEX_NEEDS_WARMUP"), "1")
            self.assertFalse((self.root / "index.sqlite3").exists())

    def test_fast_recall_with_cache_disabled_never_scans_markdown(self) -> None:
        note = self.project_note("cache-off")
        db_path, _fts5 = akb._sync_search_index(self.vault, [note])
        self.assertTrue(db_path.is_file())
        with patch.dict(os.environ, {"AKB_HOOK_FAST_RECALL": "1", "AKB_SEARCH_CACHE": "0"}):
            with patch.object(akb, "iter_scoped_notes", side_effect=AssertionError("walked vault")):
                with patch.object(akb, "read_note", side_effect=AssertionError("scanned markdown")):
                    self.assertEqual(akb.search_notes("searchneedle", str(self.project)), [])

    def test_fast_recall_serves_readable_index_while_writer_lock_is_held(self) -> None:
        import fcntl

        note = self.project_note("locked-recall")
        db_path, _fts5 = akb._sync_search_index(self.vault, [note])
        lock_path = db_path.with_name(db_path.name + ".lock")
        fd = os.open(lock_path, os.O_RDWR | os.O_NOFOLLOW)
        self.addCleanup(os.close, fd)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        os.environ.pop("AKB_INDEX_NEEDS_WARMUP", None)
        with patch.dict(os.environ, {"AKB_HOOK_FAST_RECALL": "1"}):
            rows = akb.search_notes("searchneedle", str(self.project))
            self.assertEqual([row["path"] for row in rows], [note])
            self.assertNotIn("AKB_INDEX_NEEDS_WARMUP", os.environ)

    def test_valid_to_parity_and_clock_boundaries(self) -> None:
        now = dt.datetime(2026, 11, 26, 4, tzinfo=dt.timezone.utc).astimezone()

        class FrozenDateTime(dt.datetime):
            @classmethod
            def now(cls, tz=None):
                return now.astimezone(tz) if tz is not None else now

        expected_visible = set()
        all_paths = set()
        for name, valid_to, visible in (
            ("yesterday", (now.date() - dt.timedelta(days=1)).isoformat(), False),
            ("today", now.date().isoformat(), True),
            ("future", (now.date() + dt.timedelta(days=1)).isoformat(), True),
            ("past-utc", "2026-11-26T03:59:59.999999Z", False),
            ("exact-offset", "2026-11-26T12:00:00+08:00", True),
            ("past-basic-offset", "2026-11-26T11:59:59.9+0800", False),
            ("past-local", (now.replace(tzinfo=None) - dt.timedelta(seconds=1)).isoformat(), False),
            ("future-utc", "2026-11-26T04:00:00.000001Z", True),
            ("invalid", "not-an-iso-date", True),
        ):
            path = self.project_note(name, valid_to=valid_to)
            all_paths.add(path)
            if visible:
                expected_visible.add(path)
        with patch.object(akb.dt, "datetime", FrozenDateTime):
            for cached in ("1", "0"):
                with self.subTest(cached=cached), patch.dict(os.environ, {"AKB_SEARCH_CACHE": cached}):
                    for query in ("searchneedle", ""):
                        self.assertEqual({row["path"] for row in akb.search_notes(query, str(self.project), limit=12)},
                                         expected_visible)
                        self.assertEqual({
                            row["path"] for row in akb.search_notes(query, str(self.project), limit=12, include_inactive=True)
                        }, all_paths)

    def test_recall_deduplicates_ranked_publication_and_keeps_manual_notes(self) -> None:
        session_name = "shared.md"
        session_path = self.vault / akb.session_directory() / session_name
        session_relative = session_path.relative_to(self.vault).as_posix()
        source_body = "shared session evidence"
        source_hash = hashlib.sha256(source_body.encode()).hexdigest()
        published = []
        for index in range(5):
            path = self.project_note(
                f"sessionwinner-{index}", source="gemini-distiller", source_input_hash=source_hash,
                source_session=f"  {session_relative}  " if index == 1 else (
                    str(session_path) if index == 2 else session_relative
                ),
            )
            os.utime(path, (1000 - index, 1000 - index))
            published.append(path.relative_to(self.vault).as_posix())
        akb.write_note(
            akb.session_directory(), session_name, {
                "type": "session-evidence", "project": self.project.name, "project_path": str(self.project),
                "scope": "project", "distilled_paths": published, "distilled_input_hash": source_hash,
            }, source_body,
        )
        for index in range(2):
            path = self.project_note(f"manual-{index}")
            os.utime(path, (100 + index, 100 + index))
        for query in ("", "searchneedle"):
            context = lifecycle.recall(str(self.project), query)
            self.assertIn("### sessionwinner-0", context)
            for index in range(1, 5):
                self.assertNotIn(f"### sessionwinner-{index}", context)
            self.assertIn("### manual-0", context)
            self.assertIn("### manual-1", context)
        self.assertIn("### sessionwinner-1", akb.build_context(query="searchneedle", project=str(self.project)))

    def test_empty_recall_appends_at_most_one_active_overview_without_displacement(self) -> None:
        self.project_note("project-first", "project facts")
        self.note("ordinary-user", scope="user", project_path=str(self.project))
        self.note("false-pin", scope="user", pinned=False)
        self.note("pending-pin", scope="user", pinned=True, status="pending")
        self.note("expired-overview", scope="user", context_role="user-overview", valid_to="2000-01-01")
        overview = self.note("current-overview", "x" * 1500, scope="user", context_role="user-overview")
        pinned = self.note("other-pin", scope="user", pinned=True)
        os.utime(overview, (200, 200))
        os.utime(pinned, (100, 100))
        for cached in ("1", "0"):
            with self.subTest(cached=cached), patch.dict(os.environ, {"AKB_SEARCH_CACHE": cached}):
                context = lifecycle.recall(str(self.project))
                self.assertLess(context.index("### project-first"), context.index("### current-overview"))
                self.assertIn("x" * 899 + "…", context)
                self.assertNotIn("x" * 900, context)
                for name in ("ordinary-user", "false-pin", "pending-pin", "expired-overview", "other-pin"):
                    self.assertNotIn(name, context)
                self.assertNotIn("current-overview", lifecycle.recall(str(self.project), limit=1))
        overview.unlink()
        self.assertIn("### other-pin", lifecycle.recall(str(self.project)))
        self.assertNotIn("### other-pin", lifecycle.recall(str(self.project), "project facts"))

    def test_feedback_persists_ranks_warns_filters_and_clears(self) -> None:
        manual = self.project_note("manual")
        helpful = self.project_note("helpful")
        extracted = self.project_note("extracted", evidence_level="model-extracted")
        original = manual.read_bytes()
        baseline = {row["path"]: row["score"] for row in akb.search_notes("searchneedle")}
        self.assertFalse(self.state.exists())
        result = json.loads(self.cli("feedback", "manual", "--vote", "outdated", "--reason",
                                     "obsolete", "--source", "test", "--json").stdout)
        relative = manual.relative_to(self.vault).as_posix()
        self.assertEqual(result, {"path": relative, "vote": "outdated", "reason": "obsolete", "source": "test"})
        mcp_server.call_tool("memory_feedback", {"path": "helpful", "vote": "helpful"})
        mcp_server.call_tool("memory_feedback", {"path": "extracted", "vote": "irrelevant"})
        for cached in ("1", "0"):
            with self.subTest(cached=cached), patch.dict(os.environ, {"AKB_SEARCH_CACHE": cached}):
                rows = akb.search_notes("searchneedle")
                self.assertEqual([row["path"] for row in rows], [helpful, manual])
                self.assertEqual([row["score"] for row in rows], [baseline[helpful] + 3, baseline[manual] - 5])
                self.assertEqual(rows[1]["feedback_warning"], "outdated")
                self.assertEqual(akb.search_notes("searchneedle", limit=1)[0]["path"], helpful)
                self.assertEqual(akb.search_notes("", limit=1)[0]["path"], helpful)
                self.assertIn(extracted, {row["path"] for row in akb.search_notes("searchneedle", include_inactive=True)})
                self.assertIn("负面反馈（outdated）", lifecycle.recall(str(self.project)))
                self.assertNotIn("### extracted", lifecycle.recall(str(self.project)))
        rows = mcp_server.call_tool("memory_search", {"query": "searchneedle"})
        self.assertEqual(rows[1]["feedback_warning"], "outdated")
        self.assertEqual(manual.read_bytes(), original)
        store = StateStore(self.state)
        self.assertEqual(store.get_feedback_map(self.vault)[relative]["vote"], "outdated")
        self.assertEqual(store.get_feedback_map(self.root / "other-vault"), {})
        self.assertEqual(json.loads(self.cli("feedback", "manual", "--vote", "clear", "--json").stdout),
                         {"path": relative, "vote": "clear"})
        self.assertNotIn(relative, store.get_feedback_map(self.vault))
        restored = next(row for row in akb.search_notes("searchneedle") if row["path"] == manual)
        self.assertEqual(restored["score"], baseline[manual])
        self.assertNotIn("feedback_warning", restored)

    def test_mcp_lists_and_dispatches_feedback(self) -> None:
        self.note("tool-target")
        requests = [
            {"id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}},
            {"id": 2, "method": "tools/list"},
            {"id": 3, "method": "tools/call", "params": {
                "name": "memory_feedback", "arguments": {"path": "tool-target", "vote": "helpful"},
            }},
        ]
        completed = subprocess.run(
            [sys.executable, "-B", str(SCRIPTS / "mcp_server.py")],
            input="".join(json.dumps({"jsonrpc": "2.0", **request}) + "\n" for request in requests),
            timeout=10, check=True, capture_output=True, text=True,
        )
        initialize, tools, feedback = [json.loads(line)["result"] for line in completed.stdout.splitlines()]
        self.assertEqual(initialize["serverInfo"]["version"], akb_schema.PACKAGE_VERSION)
        self.assertEqual(len(tools["tools"]), 13)
        tool = next(tool for tool in tools["tools"] if tool["name"] == "memory_feedback")
        self.assertFalse(tool["annotations"]["readOnlyHint"])
        self.assertEqual(json.loads(feedback["content"][0]["text"])["vote"], "helpful")
        with self.assertRaises(ValueError):
            mcp_server.call_tool("memory_feedback", {"path": "tool-target", "vote": "unknown"})

    def test_unreadable_feedback_keeps_search_and_recall_available(self) -> None:
        path = self.project_note("feedback-fallback")
        baseline, = akb.search_notes("searchneedle")
        for target, attribute, error in (
            (akb, "_feedback_store", RuntimeError("invalid distiller settings")),
            (StateStore, "get_feedback_map", sqlite3.OperationalError("database is locked")),
            (StateStore, "get_feedback_map", sqlite3.DatabaseError("file is not a database")),
        ):
            for cached in ("1", "0"):
                with self.subTest(error=error, cached=cached), patch.dict(os.environ, {"AKB_SEARCH_CACHE": cached}):
                    with patch.object(target, attribute, side_effect=error):
                        row, = akb.search_notes("searchneedle")
                        self.assertEqual((row["path"], row["score"]), (path, baseline["score"]))
                        self.assertNotIn("feedback_warning", row)
                        self.assertIn("### feedback-fallback", lifecycle.recall(str(self.project)))

    def test_flat_index_candidates_accept_feedback_scores(self) -> None:
        manual = self.project_note("rankable")
        extracted = self.project_note("hideable", evidence_level="model-extracted")
        db_path, fts5 = akb._sync_search_index(self.vault, [manual, extracted])
        kwargs = {
            "parsed_query": search_index.parse_query("searchneedle"),
            "prefixes": tuple(directory + "/" for directory in (
                akb.patterns_directory(), akb.knowledge_directory(),
                akb.decisions_directory(), akb.session_directory(),
            )),
            "vault": self.vault,
        }
        baseline = {row["relative"]: row["score"] for row in search_index.query_candidates(db_path, fts5, **kwargs)}
        manual_relative = manual.relative_to(self.vault).as_posix()
        extracted_relative = extracted.relative_to(self.vault).as_posix()
        self.assertEqual(set(baseline), {manual_relative, extracted_relative})
        row, = search_index.query_candidates(
            db_path, fts5, feedback_scores={manual_relative: 3, extracted_relative: -5}, **kwargs,
        )
        self.assertEqual((row["relative"], row["score"]), (manual_relative, baseline[manual_relative] + 3))
