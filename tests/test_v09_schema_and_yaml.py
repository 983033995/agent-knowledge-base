from __future__ import annotations

import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import akb  # noqa: E402
import akb_schema  # noqa: E402
import distiller  # noqa: E402
import memory_sources  # noqa: E402
import memory_sync  # noqa: E402
import search_index  # noqa: E402


class FrontmatterTests(unittest.TestCase):
    def test_indented_string_list_and_inline_comments(self) -> None:
        metadata, body = akb.parse_frontmatter(
            '---\n'
            '# ignore: this is a comment\n'
            'title: "#标题" # after quoted title\n'
            "author: O'Reilly # author comment\n"
            'url: https://example.com/page#anchor # after URL\n'
            'tags: # Obsidian list\n'
            '  - tag1\n'
            '  # between items: ignore\n'
            '  - "tag2 # inside" # outside\n'
            "  - 'tag3 # inside'\n"
            '  - 0123\n'
            '  - true\n'
            'next: value\n'
            '---\n'
            '\n# Exact body\n'
        )
        self.assertEqual(metadata, {
            "title": "#标题",
            "author": "O'Reilly",
            "url": "https://example.com/page#anchor",
            "tags": ["tag1", "tag2 # inside", "tag3 # inside", "0123", "true"],
            "next": "value",
        })
        self.assertEqual(body, "\n# Exact body\n")

    def test_literal_and_folded_blocks_preserve_text_and_end_at_next_key(self) -> None:
        metadata, body = akb.parse_frontmatter(
            "---\n"
            "literal: | # block style\n"
            "  第一行: 值\n"
            "  # literal content\n"
            "    ---\n"
            "\n"
            "folded: >\n"
            "  first line\n"
            "  second line\n"
            "\n"
            "  second paragraph\n"
            "    retained indentation\n"
            "end: value\n"
            "---\n"
            "# Body\n"
        )
        self.assertEqual(metadata, {
            "literal": "第一行: 值\n# literal content\n  ---\n",
            "folded": "first line second line\nsecond paragraph\n  retained indentation\n",
            "end": "value",
        })
        self.assertEqual(body, "# Body\n")

    def test_json_round_trip_and_comment_after_nested_json(self) -> None:
        expected = {
            "title": 'A "quoted" # title',
            "tags": ["one", "two # label"],
            "nested": {"closing": '}]" # inside', "child": [True, None, 2]},
            "enabled": False,
            "value": None,
            "number": 7,
        }
        rendered = akb.render_frontmatter(expected)
        self.assertEqual(akb.parse_frontmatter(rendered + "# Body\n"), (expected, "# Body\n"))
        text = "---\r\nnested: " + json.dumps(expected["nested"]) + " # outside\r\n---\r\n# Body\r\n"
        self.assertEqual(akb.parse_frontmatter(text), ({"nested": expected["nested"]}, "# Body\r\n"))


class SharedSchemaTests(unittest.TestCase):
    def test_shared_schema_matches_existing_interfaces(self) -> None:
        self.assertEqual(akb.PACKAGE_VERSION, akb_schema.PACKAGE_VERSION)
        self.assertEqual(memory_sources.SOURCES, akb_schema.SOURCES)
        self.assertEqual(memory_sync.SOURCES, akb_schema.SOURCES)
        self.assertEqual(memory_sync.INACTIVE_STATUSES, akb.INACTIVE_STATUSES)
        self.assertEqual(akb.TEST_FIXTURE_TYPES, frozenset(search_index.TEST_FIXTURE_TYPES))
        self.assertEqual(akb.VALIDATION_FIXTURE_TYPES, frozenset(search_index.VALIDATION_FIXTURE_TYPES))
        self.assertEqual(akb_schema.INPUT_CONTEXT_FIELDS, distiller.INPUT_CONTEXT_FIELDS)

    def test_fixture_normalization_and_lineage_keep_legacy_rules(self) -> None:
        wrapped = " \u3000'\"\u00a0TEST_FIXTURE\u3000\"'\u00a0 "
        self.assertEqual(akb_schema.normalize_type_token(wrapped), "test-fixture")
        self.assertEqual(akb_schema.normalize_type_token(True), "")
        for source, output, expected in (
            (None, None, True),
            (None, "validation", True),
            ("project", None, True),
            ("project", "reference", False),
            ("Validation", None, False),
            (wrapped, None, False),
            (wrapped, "test-fixture", True),
        ):
            with self.subTest(source=source, output=output):
                self.assertEqual(search_index.memory_type_lineage_matches(output, source), expected)
                self.assertEqual(akb_schema.memory_type_lineage_matches(
                    {"memory_type": source}, {"memory_type": output},
                ), expected)


class IsolatedVaultTests(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.vault = self.root / "vault"
        self.index = self.root / "runtime" / "legacy-index.json"
        environment = patch.dict(os.environ, {
            "AKB_CONFIG": str(ROOT / "config.example.json"),
            "AKB_VAULT": str(self.vault),
            "AKB_OBSIDIAN_REGISTRY": str(self.root / "absent-registry.json"),
            "AKB_SEARCH_INDEX": str(self.index),
            "AKB_SEARCH_CACHE": "1",
            "AKB_NOTE_LOCK_DIR": str(self.root / "note-locks"),
        })
        environment.start()
        self.addCleanup(environment.stop)

    def snapshot(self) -> dict:
        return {
            path.relative_to(self.root): (path.read_bytes(), path.stat().st_mtime_ns)
            if path.is_file() else None
            for path in self.root.rglob("*")
        }

    def test_health_does_not_create_missing_vault_or_managed_directories(self) -> None:
        for vault_exists in (False, True):
            if vault_exists:
                self.vault.mkdir()
            before = self.snapshot()
            for quick in (False, True):
                with self.subTest(vault_exists=vault_exists, quick=quick):
                    self.assertEqual(akb.health_report(quick=quick)["notes_checked"], 0)
                    self.assertEqual(self.snapshot(), before)

    def test_health_reads_notes_without_creating_or_migrating_index(self) -> None:
        directory = self.vault / akb.knowledge_directory()
        directory.mkdir(parents=True)
        (directory / "note.md").write_text("# Note\n\n[[Missing]]\n", encoding="utf-8")
        for legacy_index in (False, True):
            if legacy_index:
                self.index.parent.mkdir()
                self.index.write_text('{"legacy": true}\n', encoding="utf-8")
            before = self.snapshot()
            for quick in (True, False):
                with self.subTest(legacy_index=legacy_index, quick=quick):
                    report = akb.health_report(quick=quick)
                    self.assertEqual(report["notes_checked"], 1)
                    self.assertEqual(report["missing_frontmatter"]["count"], 1)
                    self.assertEqual(report["broken_wikilinks"]["count"], 0 if quick else 1)
                    self.assertEqual(self.snapshot(), before)

    def test_capture_opt_out_only_skips_maintenance_template(self) -> None:
        with_template = akb.capture_note(source="manual", title="With template")
        without_template = akb.capture_note(
            source="manual", title="Without template", summary="Keeps content",
            include_maintenance_template=False,
        )
        self.assertIn("## 维护提示", akb.read_note(with_template)[1])
        metadata, body = akb.read_note(without_template)
        self.assertEqual(metadata["title"], "Without template")
        self.assertIn("Keeps content", body)
        self.assertNotIn("## 维护提示", body)
        self.assertNotIn("- 适用条件：", body)

    def test_inactive_statuses_are_hidden_in_scan_and_index(self) -> None:
        expected = set()
        for status in sorted(akb_schema.INACTIVE_STATUSES | {"active"}):
            expected.add(akb.write_note(
                akb.knowledge_directory(), f"{status}.md",
                {"status": status, "title": "schema status marker"}, "schema status marker",
            ))
        for cache in ("0", "1"):
            with self.subTest(cache=cache), patch.dict(os.environ, {"AKB_SEARCH_CACHE": cache}):
                self.assertEqual(
                    [row["path"].stem for row in akb.search_notes("schema status marker")],
                    ["active"],
                )
                self.assertEqual(
                    {row["path"] for row in akb.search_notes(
                        "schema status marker", include_inactive=True, limit=20,
                    )}, expected,
                )


if __name__ == "__main__":
    unittest.main()
