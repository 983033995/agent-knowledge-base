from __future__ import annotations

import hashlib
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import akb
import distiller
import knowledge_audit
import search_index


class RetrievalCorrectnessTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.vault = Path(self.temp.name) / "vault"
        self.config = Path(self.temp.name) / "config.json"
        self.config.write_text(json.dumps({
            "vault_path": str(self.vault),
            "auto_discover_obsidian": False,
            "session_directory": "00-Inbox/_agent-sessions",
            "knowledge_directory": "10-技术笔记",
            "patterns_directory": "10-技术笔记/patterns",
            "decisions_directory": "10-技术笔记",
            "managed_directories": ["00-Inbox/_agent-sessions", "10-技术笔记", "10-技术笔记/patterns"],
            "search_all_markdown": False,
            "search_directories": ["00-Inbox/_agent-sessions", "10-技术笔记"],
            "search_exclude_directories": [],
        }), encoding="utf-8")
        self.env = patch.dict(os.environ, {
            "AKB_CONFIG": str(self.config),
            "AKB_VAULT": str(self.vault),
            "AKB_SEARCH_INDEX": str(Path(self.temp.name) / "index.json"),
            "AKB_STATE_DB": str(Path(self.temp.name) / "state.sqlite3"),
            "AKB_NOTE_LOCK_DIR": str(Path(self.temp.name) / "locks"),
            "AKB_DISTILLER_AUTOSTART": "0",
        })
        self.env.start()
        akb._CONFIG_CACHE = None
        akb._CONFIG_CACHE_KEY = None
        akb._SEARCH_INDEX_MEM = None
        akb._SEARCH_INDEX_MEM_KEY = None

    def tearDown(self) -> None:
        self.env.stop()
        akb._CONFIG_CACHE = None
        akb._CONFIG_CACHE_KEY = None
        akb._SEARCH_INDEX_MEM = None
        akb._SEARCH_INDEX_MEM_KEY = None
        self.temp.cleanup()

    def note(self, filename: str, body: str = "检索正确性验证词", *, directory: str | None = None, **metadata) -> Path:
        target_dir = directory or akb.knowledge_directory()
        return akb.write_note(target_dir, filename, {
            "title": filename,
            "type": "knowledge",
            "project": "",
            **metadata,
        }, body)

    def test_candidate_starvation_recovers_valid_notes_across_batches(self) -> None:
        valid_low = self.note("valid-low.md", "starvationkeyword xembedneedle", title="Valid Low")
        valid_high = self.note(
            "valid-high.md",
            "starvationkeyword xembedneedle",
            directory=akb.patterns_directory(),
            title="Valid High",
        )
        os.utime(valid_low, (10, 10))
        os.utime(valid_high, (5, 5))

        for index in range(10):
            if index % 2 == 0:
                stale = self.note(
                    f"stale-distilled-{index:02d}.md",
                    "starvationkeyword xembedneedle",
                    title="Stale Distilled",
                    source="gemini-distiller",
                    source_session="00-Inbox/_agent-sessions/missing-source.md",
                    source_input_hash="deadbeef",
                )
            else:
                stale = self.note(
                    f"stale-sync-{index:02d}.md",
                    "starvationkeyword xembedneedle",
                    title="Unpublished Sync",
                    managed_by="akb-sync",
                )
            os.utime(stale, (1000 + index, 1000 + index))

        with patch("memory_sync.published_notes", return_value=set()):
            with patch.dict(os.environ, {"AKB_SEARCH_CANDIDATE_LIMIT": "4", "AKB_SEARCH_CACHE": "1"}):
                fts_rows = akb.search_notes("starvationkeyword", limit=2)
                infix_rows = akb.search_notes("embedneedle", limit=2)
            with patch.dict(os.environ, {"AKB_SEARCH_CACHE": "0"}):
                uncached_rows = akb.search_notes("starvationkeyword", limit=2)

        self.assertEqual([row["path"] for row in fts_rows], [valid_high, valid_low])
        self.assertEqual([row["path"] for row in infix_rows], [valid_high, valid_low])
        self.assertEqual([row["path"] for row in fts_rows], [row["path"] for row in uncached_rows])

    def test_candidate_starvation_default_2000_limit_with_2001_stale_notes(self) -> None:
        area = self.vault / akb.knowledge_directory()
        area.mkdir(parents=True, exist_ok=True)
        valid = self.note("valid-survivor.md", "massivestarvationtoken", title="Survivor")
        os.utime(valid, (1, 1))

        for index in range(2001):
            stale_path = area / f"stale-{index:04d}.md"
            stale_path.write_text(
                "---\n"
                f"title: stale-{index:04d}\n"
                "type: knowledge\n"
                "source: gemini-distiller\n"
                "source_session: 00-Inbox/_agent-sessions/missing.md\n"
                "source_input_hash: stalehash\n"
                "---\n"
                "massivestarvationtoken\n",
                encoding="utf-8",
            )

        rows = akb.search_notes("massivestarvationtoken", limit=1)
        self.assertEqual([row["path"] for row in rows], [valid])

    def test_candidate_continuation_common_path_single_batch_and_bounded_at_max_batches(self) -> None:
        for index in range(6):
            item = self.note(f"active-{index}.md", "commonpathtoken", title=f"Active {index}")
            os.utime(item, (100 + index, 100 + index))

        # Warm index first so we only count candidate batch iterations during search.
        self.assertEqual(len(akb.search_notes("commonpathtoken", limit=2)), 2)

        batch_yields = 0
        original_batches = search_index._text_candidate_batches

        def counting_batches(*args, **kwargs):
            nonlocal batch_yields
            for batch in original_batches(*args, **kwargs):
                batch_yields += 1
                yield batch

        with patch.object(search_index, "_text_candidate_batches", side_effect=counting_batches), patch.dict(
            os.environ, {"AKB_SEARCH_CANDIDATE_LIMIT": "3"},
        ):
            rows = akb.search_notes("commonpathtoken", limit=2)
        self.assertEqual(len(rows), 2)
        self.assertEqual(batch_yields, 1)

        # Exceeding MAX_CANDIDATE_BATCHES (4 * 2 = 8 stale candidates) stops cleanly without scanning further.
        far_valid = self.note("beyond-fourth-batch.md", "boundedcapword", title="Too Far")
        os.utime(far_valid, (1, 1))
        for index in range(9):
            stale = self.note(
                f"cap-stale-{index:02d}.md",
                "boundedcapword",
                title="Cap Stale",
                source="gemini-distiller",
                source_session="00-Inbox/_agent-sessions/missing.md",
                source_input_hash="deadbeef",
            )
            os.utime(stale, (500 + index, 500 + index))

        batch_yields = 0
        with patch.object(search_index, "_text_candidate_batches", side_effect=counting_batches), patch.dict(
            os.environ, {"AKB_SEARCH_CANDIDATE_LIMIT": "2"},
        ):
            capped = akb.search_notes("boundedcapword", limit=1)
        self.assertEqual(capped, [])
        self.assertEqual(batch_yields, search_index.MAX_CANDIDATE_BATCHES)

    def test_source_memory_type_change_invalidates_output_without_touching_context_hash(self) -> None:
        self.assertNotIn("memory_type", distiller.INPUT_CONTEXT_FIELDS)

        source_body = "源会话正文：部署回滚检查清单"
        body_hash = hashlib.sha256(source_body.strip().encode("utf-8")).hexdigest()
        base_source_meta = {
            "title": "部署会话",
            "type": "session-evidence",
            "status": "distilled",
            "project": "akb-demo",
            "project_path": "/workspace/akb-demo",
            "project_key": "/workspace/akb-demo",
            "scope": "project",
            "distilled_input_hash": body_hash,
        }
        ctx_hash_before = distiller.input_context_hash(base_source_meta)

        output = self.note(
            "distilled-rollback.md",
            "回滚检查独特词条",
            source="gemini-distiller",
            managed_by="akb-distiller",
            project="akb-demo",
            project_path="/workspace/akb-demo",
            project_key="/workspace/akb-demo",
            scope="project",
            source_session=f"{akb.session_directory()}/source.md",
            source_input_hash=body_hash,
            source_context_hash=ctx_hash_before,
        )
        output_rel = output.relative_to(akb.vault_path()).as_posix()
        source = akb.write_note(
            akb.session_directory(),
            "source.md",
            {**base_source_meta, "distilled_paths": [output_rel]},
            source_body,
            overwrite=True,
        )

        # Both missing memory_type (or empty string vs missing): treated as current.
        output_meta, _ = akb.read_note(output)
        self.assertTrue(akb._current_distilled_output(output, dict(output_meta, memory_type="")))
        self.assertEqual([row["path"] for row in akb.search_notes("回滚检查独特词条")], [output])
        audit_before = knowledge_audit.audit_report()
        self.assertEqual(audit_before["generated"]["lineage"].get("current"), 1)
        self.assertEqual(audit_before["effective"]["generated_default_visible"], 1)

        # Changing source memory_type to validation must not alter input_context_hash,
        # yet must hide the old distilled output from default recall and mark lineage non-current.
        akb.update_note_metadata(source, {"memory_type": "validation"}, expected_input_hash=body_hash)
        updated_source_meta, _ = akb.read_note(source)
        self.assertEqual(distiller.input_context_hash(updated_source_meta), ctx_hash_before)

        self.assertFalse(akb._current_distilled_output(output, output_meta))
        for cache_flag in ("1", "0"):
            with self.subTest(cache=cache_flag), patch.dict(os.environ, {"AKB_SEARCH_CACHE": cache_flag}):
                self.assertEqual(akb.search_notes("回滚检查独特词条"), [])
                self.assertEqual(
                    [row["path"] for row in akb.search_notes("回滚检查独特词条", include_inactive=True)],
                    [output],
                )

        audit_after = knowledge_audit.audit_report()
        self.assertNotIn("current", audit_after["generated"]["lineage"])
        self.assertEqual(audit_after["generated"]["lineage"].get("stale_source_memory_type"), 1)
        self.assertEqual(audit_after["effective"]["generated_default_visible"], 0)
        self.assertEqual(audit_after["effective"]["generated_default_excluded"], 1)

    def test_test_fixture_underscore_and_hyphen_aliases_are_equivalent(self) -> None:
        note_underscore = self.note("type-underscore.md", "fixturealiasmarker", type="test_fixture")
        note_hyphen = self.note("type-hyphen.md", "fixturealiasmarker", type="test-fixture")
        mem_underscore = self.note(
            "mem-underscore.md", "fixturealiasmarker", type="knowledge", memory_type="test_fixture",
        )
        mem_hyphen = self.note(
            "mem-hyphen.md", "fixturealiasmarker", type="knowledge", memory_type="test-fixture",
        )
        validation_note = self.note("type-validation.md", "fixturealiasmarker", type="validation")
        ordinary = self.note("ordinary.md", "fixturealiasmarker", type="knowledge")

        expected_fixtures = {note_underscore, note_hyphen, mem_underscore, mem_hyphen}

        for cache_flag in ("1", "0"):
            with self.subTest(cache=cache_flag), patch.dict(os.environ, {"AKB_SEARCH_CACHE": cache_flag}):
                self.assertEqual(
                    [row["path"] for row in akb.search_notes("fixturealiasmarker")],
                    [ordinary],
                )
                self.assertEqual(
                    [row["path"] for row in akb.search_notes("fixturealiasmarker", include_inactive=True)],
                    [ordinary],
                )
                self.assertEqual(
                    {row["path"] for row in akb.search_notes("fixturealiasmarker", memory_type="test_fixture")},
                    expected_fixtures,
                )
                self.assertEqual(
                    {row["path"] for row in akb.search_notes("fixturealiasmarker", memory_type="test-fixture")},
                    expected_fixtures,
                )
                self.assertEqual(
                    {row["path"] for row in akb.search_notes("fixturealiasmarker", memory_type="TEST_FIXTURE")},
                    expected_fixtures,
                )
                self.assertEqual(
                    {row["path"] for row in akb.search_notes("fixturealiasmarker", memory_type="validation")},
                    {validation_note},
                )

        parser = akb.build_parser()
        self.assertEqual(
            parser.parse_args(["search", "fixturealiasmarker", "--memory-type", "test_fixture"]).memory_type,
            "test_fixture",
        )
        self.assertEqual(
            parser.parse_args(["context", "--memory-type", "test_fixture"]).memory_type,
            "test_fixture",
        )

        audit = knowledge_audit.audit_report()
        self.assertEqual(audit["effective"]["validation_or_fixture_notes"], 5)
        self.assertEqual(audit["effective"]["eligible_for_default_retrieval"], 1)


if __name__ == "__main__":
    unittest.main()
