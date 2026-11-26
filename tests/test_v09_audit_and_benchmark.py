"""Isolated checks for v0.9 audit metrics and retrieval-benchmark cases."""

from __future__ import annotations

import datetime as dt
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import akb
import knowledge_audit
import retrieval_benchmark


def write_note(vault: Path, relative: str, metadata: dict, body: str) -> Path:
    path = vault / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    frontmatter = "\n".join(
        f"{key}: {json.dumps(value, ensure_ascii=False)}"
        for key, value in metadata.items()
    )
    path.write_text(f"---\n{frontmatter}\n---\n{body}\n", encoding="utf-8")
    return path


def snapshot(root: Path) -> dict:
    data = {}
    for path in root.rglob("*"):
        if path.is_file():
            data[path.relative_to(root).as_posix()] = path.read_bytes()
    return data


def audit_vault(vault: Path) -> dict:
    root = vault.parent
    env = {
        "AKB_VAULT": str(vault),
        "AKB_CONFIG": str(ROOT / "config.example.json"),
        "AKB_DISTILLER_AUTOSTART": "0",
        "AKB_SEARCH_INDEX": str(root / "search-index.sqlite3"),
        "AKB_STATE_DB": str(root / "state.sqlite3"),
    }
    with patch.dict(os.environ, env), patch.object(akb, "_CONFIG_CACHE", None), patch.object(
        akb, "_CONFIG_CACHE_KEY", None
    ), patch.object(akb, "_CONFIG_CACHE_REGISTRY_PATH", None), patch.object(
        akb, "_SEARCH_INDEX_MEM", None
    ), patch.object(akb, "_SEARCH_INDEX_MEM_KEY", None):
        before = snapshot(root)
        result = knowledge_audit.audit_report()
        after = snapshot(root)
    if before != after:
        raise AssertionError("knowledge audit wrote vault, index, or state files")
    return result


class ValidToAuditTests(unittest.TestCase):
    def test_valid_to_expiry_is_strict_for_dates_and_instants(self) -> None:
        now = dt.datetime(2024, 5, 6, 7, 8, 9, tzinfo=dt.timezone.utc)
        self.assertFalse(knowledge_audit.valid_to_is_expired("2024-05-06", now))
        self.assertTrue(knowledge_audit.valid_to_is_expired("2024-05-05", now))
        self.assertFalse(knowledge_audit.valid_to_is_expired("  2024-05-06  ", now))
        end = dt.datetime(2024, 5, 6, 23, 59, 59, tzinfo=dt.timezone.utc)
        nxt = dt.datetime(2024, 5, 7, 0, 0, tzinfo=dt.timezone.utc)
        self.assertFalse(knowledge_audit.valid_to_is_expired("2024-05-06", end))
        self.assertTrue(knowledge_audit.valid_to_is_expired("2024-05-06", nxt))
        self.assertFalse(knowledge_audit.valid_to_is_expired("2024-05-06T07:08:09Z", now))
        self.assertFalse(knowledge_audit.valid_to_is_expired("2024-05-06T07:08:09+00:00", now))
        self.assertTrue(knowledge_audit.valid_to_is_expired("2024-05-06T07:08:08Z", now))
        self.assertFalse(knowledge_audit.valid_to_is_expired("2024-05-06T15:08:09+08:00", now))
        self.assertTrue(knowledge_audit.valid_to_is_expired("2024-05-06T15:08:08+08:00", now))
        self.assertFalse(knowledge_audit.valid_to_is_expired("2024-05-06 08:00:00", now))
        self.assertTrue(knowledge_audit.valid_to_is_expired("2024-05-06 07:00:00", now))
        for value in ("", "soon", "2024-13-01", None, False, True):
            self.assertFalse(knowledge_audit.valid_to_is_expired(value, now))

    def test_expired_sample_skips_stopped_notes_and_stays_bounded(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            vault = root / "vault"
            local_now = dt.datetime.now().astimezone().replace(microsecond=0)
            utc_now = dt.datetime.now(dt.timezone.utc).replace(microsecond=0)
            today = local_now.date().isoformat()
            yesterday = (local_now.date() - dt.timedelta(days=1)).isoformat()
            tomorrow = (local_now.date() + dt.timedelta(days=1)).isoformat()
            past_hour = (utc_now - dt.timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
            future_hour = (utc_now + dt.timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
            notes = {
                "10-技术笔记/expired-date.md": {"valid_to": yesterday, "title": "date-past"},
                "10-技术笔记/expired-zulu.md": {"valid_to": past_hour, "title": "zulu-past"},
                "10-技术笔记/expired-offset.md": {"valid_to": "1999-05-06T07:08:09+00:00", "title": "offset-past"},
                "10-技术笔记/valid-today.md": {"valid_to": today, "title": "date-today"},
                "10-技术笔记/valid-tomorrow.md": {"valid_to": tomorrow, "title": "date-next"},
                "10-技术笔记/valid-future.md": {"valid_to": future_hour, "title": "instant-next"},
                "10-技术笔记/valid-bad.md": {"valid_to": "not-a-date", "title": "bad-date"},
                "10-技术笔记/stopped-superseded.md": {
                    "valid_to": yesterday, "title": "superseded-note", "status": "superseded",
                },
                "10-技术笔记/stopped-archived.md": {
                    "valid_to": yesterday, "title": "archived-note", "status": "archived",
                },
                "10-技术笔记/stopped-inactive.md": {
                    "valid_to": yesterday, "title": "inactive-note", "status": "inactive",
                },
            }
            for relative, metadata in notes.items():
                payload = {"type": "knowledge", "status": metadata.pop("status", "active")}
                payload.update(metadata)
                write_note(vault, relative, payload, "body")
            write_note(
                vault,
                "99-归档/hidden-expired.md",
                {"type": "knowledge", "status": "active", "title": "archived-dir", "valid_to": "1990-01-01"},
                "outside search scope",
            )
            for index in range(knowledge_audit.EXPIRED_SAMPLE_LIMIT + 3):
                write_note(
                    vault,
                    f"10-技术笔记/extra-expired-{index:02d}.md",
                    {
                        "type": "knowledge",
                        "status": "active",
                        "title": f"extra-{index:02d}",
                        "valid_to": "1991-01-01",
                    },
                    "extra",
                )

            result = audit_vault(vault)
            self.assertEqual(result["status"], "ok")
            self.assertTrue(result["read_only"])
            self.assertEqual(result["cloud_requests"], 0)
            observed = dt.datetime.fromisoformat(result["observed_at"])
            self.assertEqual(observed.utcoffset(), dt.timedelta(0))
            rolled = dt.datetime.now().astimezone().date() > local_now.date()
            extra = knowledge_audit.EXPIRED_SAMPLE_LIMIT + 3
            expected_count = 3 + extra + (1 if rolled else 0)
            expired = result["expired_by_valid_to"]
            self.assertEqual(expired["count"], expected_count)
            self.assertEqual(len(expired["sample"]), knowledge_audit.EXPIRED_SAMPLE_LIMIT)
            sample_paths = [item["path"] for item in expired["sample"]]
            self.assertEqual(sample_paths, sorted(sample_paths))
            self.assertNotIn("99-归档/hidden-expired.md", sample_paths)
            self.assertNotIn("10-技术笔记/stopped-superseded.md", sample_paths)
            self.assertNotIn("10-技术笔记/stopped-archived.md", sample_paths)
            self.assertNotIn("10-技术笔记/stopped-inactive.md", sample_paths)
            self.assertNotIn("10-技术笔记/valid-future.md", sample_paths)
            self.assertNotIn("10-技术笔记/valid-bad.md", sample_paths)
            self.assertNotIn(str(vault), json.dumps(result, ensure_ascii=False))
            self.assertFalse((root / "state.sqlite3").exists())
            self.assertFalse((root / "search-index.sqlite3").exists())


class ConsolidationAuditTests(unittest.TestCase):
    def test_cross_source_groups_are_deterministic_and_do_not_modify_notes(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            vault = root / "vault"
            source = write_note(
                vault,
                "00-Inbox/_agent-sessions/origin.md",
                {"type": "session-evidence", "title": "origin-session"},
                "source body",
            )
            secret_title = "ZZSecretTitle9182"
            write_note(
                vault,
                "10-技术笔记/pair-a.md",
                {
                    "type": "knowledge",
                    "status": "active",
                    "title": secret_title,
                    "project": "AuditProject",
                    "source_session": str(source.resolve()),
                },
                "one",
            )
            write_note(
                vault,
                "10-技术笔记/pair-b.md",
                {
                    "type": "knowledge",
                    "status": "active",
                    "title": secret_title,
                    "project": "AuditProject",
                },
                "two",
            )
            write_note(
                vault,
                "10-技术笔记/cross-a.md",
                {"type": "knowledge", "status": "active", "title": "CrossProjectTitle9182", "project": "left"},
                "left",
            )
            write_note(
                vault,
                "10-技术笔记/cross-b.md",
                {"type": "knowledge", "status": "active", "title": "CrossProjectTitle9182", "project": "right"},
                "right",
            )
            write_note(
                vault,
                "10-技术笔记/topic-a.md",
                {
                    "type": "knowledge",
                    "status": "active",
                    "title": "TopicLeft9182",
                    "project": "topicproj",
                    "topic": "Index Refresh 9182",
                    "source": "writer-a",
                },
                "topic",
            )
            write_note(
                vault,
                "10-技术笔记/topic-b.md",
                {
                    "type": "knowledge",
                    "status": "active",
                    "title": "TopicRight9182",
                    "project": "topicproj",
                    "topics": ["Index Refresh 9182"],
                    "source_session": "sessions/other.md",
                },
                "topic",
            )
            write_note(
                vault,
                "10-技术笔记/same-a.md",
                {
                    "type": "knowledge",
                    "status": "active",
                    "title": "SameSessionTitle9182",
                    "project": "sameproj",
                    "source_session": "sessions/same.md",
                },
                "same",
            )
            write_note(
                vault,
                "10-技术笔记/same-b.md",
                {
                    "type": "knowledge",
                    "status": "active",
                    "title": "SameSessionTitle9182",
                    "project": "sameproj",
                    "source_session": "sessions/same.md",
                },
                "same",
            )
            write_note(
                vault,
                "10-技术笔记/archived-copy.md",
                {
                    "type": "knowledge",
                    "status": "archived",
                    "title": secret_title,
                    "project": "AuditProject",
                },
                "stopped",
            )

            result = audit_vault(vault)
            encoded = json.dumps(result, ensure_ascii=False)
            self.assertNotIn(secret_title.casefold(), encoded)
            self.assertNotIn("CrossProjectTitle9182", encoded)
            self.assertNotIn(str(source.resolve()), encoded)
            self.assertNotIn(str(vault.resolve()), encoded)
            groups = result["consolidation_candidates"]["cross_source_groups"]
            self.assertEqual(result["consolidation_candidates"]["group_count"], 3)
            self.assertEqual([group["match"] for group in groups], ["project-topic", "project-title", "title"])

            secret_key = "auditproject\n" + knowledge_audit.normalize_consolidation_label(secret_title)
            secret_fp = knowledge_audit.consolidation_fingerprint("project-title", secret_key)
            title_fp = knowledge_audit.consolidation_fingerprint(
                "title", knowledge_audit.normalize_consolidation_label("CrossProjectTitle9182"),
            )
            topic_key = "topicproj\n" + knowledge_audit.normalize_consolidation_label("Index Refresh 9182")
            topic_fp = knowledge_audit.consolidation_fingerprint("project-topic", topic_key)
            same_fp = knowledge_audit.consolidation_fingerprint(
                "project-title",
                "sameproj\n" + knowledge_audit.normalize_consolidation_label("SameSessionTitle9182"),
            )
            by_fp = {group["key_fingerprint"]: group for group in groups}
            self.assertEqual(set(by_fp), {secret_fp, title_fp, topic_fp})
            self.assertNotIn(same_fp, by_fp)
            secret = by_fp[secret_fp]
            self.assertEqual(secret["members"], ["10-技术笔记/pair-a.md", "10-技术笔记/pair-b.md"])
            self.assertEqual(secret["project"], "auditproject")
            self.assertEqual(secret["file_count"], 2)
            self.assertGreaterEqual(secret["source_count"], 2)
            self.assertIn("session:00-inbox/_agent-sessions/origin.md", secret["sources"])
            self.assertEqual(by_fp[title_fp]["project"], "")
            self.assertEqual(by_fp[topic_fp]["match"], "project-topic")

    def test_consolidation_report_truncates_to_top_groups(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            vault = Path(directory) / "vault"
            fingerprints = []
            total = knowledge_audit.CONSOLIDATION_GROUP_LIMIT + 1
            for index in range(total):
                title = f"trunc group {index:02d}"
                fingerprints.append(knowledge_audit.consolidation_fingerprint(
                    "project-title",
                    "trunc\n" + knowledge_audit.normalize_consolidation_label(title),
                ))
                write_note(
                    vault,
                    f"10-技术笔记/g{index:02d}-a.md",
                    {"type": "knowledge", "status": "active", "title": title, "project": "trunc"},
                    "a",
                )
                write_note(
                    vault,
                    f"10-技术笔记/g{index:02d}-b.md",
                    {
                        "type": "knowledge",
                        "status": "active",
                        "title": title,
                        "project": "trunc",
                        "source_session": f"sessions/g{index:02d}.md",
                    },
                    "b",
                )
            result = audit_vault(vault)
            report = result["consolidation_candidates"]
            returned = [group["key_fingerprint"] for group in report["cross_source_groups"]]
            self.assertEqual(report["group_count"], total)
            self.assertEqual(returned, sorted(fingerprints)[: knowledge_audit.CONSOLIDATION_GROUP_LIMIT])
            encoded = json.dumps(result, ensure_ascii=False)
            self.assertNotIn("trunc group", encoded)


class RetrievalBenchmarkV09Tests(unittest.TestCase):
    def test_benchmark_cases_cover_continuation_and_expiry(self) -> None:
        cases = retrieval_benchmark.benchmark_cases()
        self.assertGreaterEqual(len(cases), 100)
        self.assertLessEqual(len(cases), 200)
        kinds = [case["kind"] for case in cases]
        self.assertGreaterEqual(kinds.count("expired_valid_to"), 3)
        self.assertGreaterEqual(kinds.count("candidate_continuation"), 3)
        modes = {case.get("mode") for case in cases}
        self.assertIn("project_not_displaced", modes)
        self.assertIn("overview_fill", modes)
        self.assertIn("source_session", modes)
        expired = [case for case in cases if case["kind"] == "expired_valid_to"]
        self.assertTrue(any(case.get("capability") == "valid_to_filter" for case in expired))
        self.assertTrue(any(case.get("include_inactive") for case in expired))

    def test_holdout_special_cases_pass_and_report_capability_gates(self) -> None:
        result = retrieval_benchmark.run_benchmark("holdout")
        for kind in ("candidate_continuation", "expired_valid_to"):
            self.assertIn(kind, result["special_cases"])
            self.assertGreaterEqual(result["special_cases"][kind]["count"], 3)
            self.assertEqual(result["special_cases"][kind]["pass_rate"], 1)
        gates = result["capability_gates"]
        self.assertEqual(gates, retrieval_benchmark.retrieval_capabilities())
        self.assertEqual(
            set(gates),
            {"strict_recall", "valid_to_filter", "user_overview_fill", "source_session_dedupe"},
        )
        self.assertEqual(len(set(gates.values())), 1)
        self.assertTrue(all(isinstance(value, bool) for value in gates.values()))
        self.assertTrue(all(item["pass_rate"] == 1 for item in result["special_cases"].values()))
        self.assertEqual(retrieval_benchmark.benchmark_exit_code(result), 0)
        self.assertFalse(result["failures"])


class ValidToParserTests(unittest.TestCase):
    def test_python39_fraction_offset_and_overflow_boundaries(self) -> None:
        now = dt.datetime(2024, 5, 6, 7, 8, 9, tzinfo=dt.timezone.utc)
        self.assertTrue(knowledge_audit.valid_to_is_expired("2024-05-06T07:08:08.1Z", now))
        self.assertFalse(knowledge_audit.valid_to_is_expired("2024-05-06T07:08:09.1Z", now))
        self.assertTrue(knowledge_audit.valid_to_is_expired("2024-05-06T15:08:08+0800", now))
        self.assertFalse(knowledge_audit.valid_to_is_expired("2024-05-06T15:08:09+0800", now))
        self.assertFalse(knowledge_audit.valid_to_is_expired("9999-12-31T20:00:00-05:00", now))
        local = dt.datetime(2026, 11, 26, 0, 30, tzinfo=dt.timezone(dt.timedelta(hours=8)))
        utc = local.astimezone(dt.timezone.utc)
        self.assertEqual(utc.date().isoformat(), "2026-11-25")
        self.assertFalse(knowledge_audit.valid_to_is_expired("2026-11-25", utc))
        self.assertTrue(knowledge_audit.valid_to_is_expired("2026-11-25", local))
        clock = knowledge_audit._expiry_now()
        self.assertIsNotNone(clock.tzinfo)
        self.assertEqual(clock.utcoffset(), dt.datetime.now().astimezone().utcoffset())

    def test_checker_errors_degrade_and_present_checker_is_authoritative(self) -> None:
        now = dt.datetime(2024, 5, 6, 7, 8, 9, tzinfo=dt.timezone.utc)

        def explode(value: object, moment: dt.datetime) -> bool:
            raise OverflowError(str(value) + moment.isoformat())

        with patch.object(akb.search_index, "note_is_expired", explode, create=True):
            self.assertFalse(knowledge_audit.valid_to_is_expired("2020-01-01", now))
        with patch.object(akb.search_index, "note_is_expired", lambda value, moment: True, create=True):
            self.assertTrue(knowledge_audit.valid_to_is_expired("2999-01-01", now))


class RedactionAndExpiredCandidateTests(unittest.TestCase):
    def test_expired_notes_are_not_eligible_or_consolidation_candidates(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            vault = Path(directory) / "vault"
            write_note(
                vault,
                "10-技术笔记/live.md",
                {"type": "knowledge", "status": "active", "title": "LiveNote9182", "project": "keep"},
                "live",
            )
            write_note(
                vault,
                "10-技术笔记/expired-a.md",
                {
                    "type": "knowledge",
                    "status": "active",
                    "title": "ExpiredPair9182",
                    "project": "keep",
                    "valid_to": "1990-01-01",
                    "source_session": "sessions/a.md",
                },
                "old",
            )
            write_note(
                vault,
                "10-技术笔记/expired-b.md",
                {
                    "type": "knowledge",
                    "status": "active",
                    "title": "ExpiredPair9182",
                    "project": "keep",
                    "valid_to": "1990-01-02T00:00:00.1Z",
                    "source_session": "sessions/b.md",
                },
                "older",
            )
            result = audit_vault(vault)
            expired = result["expired_by_valid_to"]
            self.assertEqual(expired["count"], 2)
            self.assertEqual(
                [item["path"] for item in expired["sample"]],
                ["10-技术笔记/expired-a.md", "10-技术笔记/expired-b.md"],
            )
            self.assertEqual(result["effective"]["eligible_for_default_retrieval"], 1)
            self.assertEqual(result["consolidation_candidates"]["group_count"], 0)
            self.assertEqual(result["consolidation_candidates"]["cross_source_groups"], [])

    def test_path_like_project_and_windows_source_are_redacted(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            vault = Path(directory) / "vault"
            project = "/Volumes" + "/资料盘/secret-vault/demo"
            windows_source = "C:" + "\\" + "Users\\alice\\note.md"
            drive_source = "D:" + "\\" + "data\\project.txt"
            write_note(
                vault,
                "10-技术笔记/path-a.md",
                {
                    "type": "knowledge",
                    "status": "active",
                    "title": "PathPair9182",
                    "project": project,
                    "source_session": windows_source,
                },
                "a",
            )
            write_note(
                vault,
                "10-技术笔记/path-b.md",
                {
                    "type": "knowledge",
                    "status": "active",
                    "title": "PathPair9182",
                    "project": project,
                    "source": drive_source,
                },
                "b",
            )
            result = audit_vault(vault)
            encoded = json.dumps(result, ensure_ascii=False)
            digest = knowledge_audit._path_digest(project.casefold())
            groups = result["consolidation_candidates"]["cross_source_groups"]
            self.assertEqual(len(groups), 1)
            self.assertEqual(groups[0]["project"], digest)
            self.assertNotIn(project, encoded)
            self.assertNotIn("资料盘", encoded)
            self.assertNotIn(json.dumps(windows_source)[1:-1], encoded)
            self.assertNotIn(json.dumps(drive_source)[1:-1], encoded)
            self.assertNotIn(":\\", encoded)
            self.assertNotIn("PathPair9182", encoded)
            self.assertNotIn("Users", " ".join(groups[0]["sources"]))

    def test_embedded_absolute_paths_are_redacted_from_sources(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            vault = Path(directory) / "vault"
            embedded_posix = "extracted from /" + "Users/alice/repo/app.py"
            embedded_volume = "copied from /" + "Volumes/secret/vault/a.md"
            embedded_home = "mirrored from /" + "home/alice/repo/b.md"
            embedded_windows = "exported from C:" + "\\" + "Users\\alice\\repo\\c.py"
            embedded_uri = "synced from file:///" + "home/alice/repo/d.md"
            sources = (embedded_posix, embedded_volume, embedded_home, embedded_windows, embedded_uri)
            for index, source in enumerate(sources):
                write_note(
                    vault,
                    f"10-技术笔记/embedded-{index}.md",
                    {
                        "type": "knowledge",
                        "status": "active",
                        "title": "EmbeddedPathPair9182",
                        "project": "embedded-project",
                        "source_session": source,
                    },
                    f"body-{index}",
                )
            result = audit_vault(vault)
            encoded = json.dumps(result, ensure_ascii=False)
            groups = result["consolidation_candidates"]["cross_source_groups"]
            self.assertEqual(len(groups), 1)
            self.assertEqual(groups[0]["file_count"], 5)
            joined = " ".join(groups[0]["sources"])
            expected = knowledge_audit._path_digest("extracted from /" + "Users/alice/repo/app.py")
            self.assertIn(expected, joined)
            self.assertTrue(all("path:" in item for item in groups[0]["sources"]))
            self.assertNotIn("alice", encoded)
            self.assertNotIn("Users", encoded)
            self.assertNotIn("Volumes", encoded)
            self.assertNotIn("file://", encoded)
            self.assertNotIn("repo/app.py", encoded)
            self.assertNotIn("repo\\", encoded)

    def test_quoted_spaced_prefixed_and_expired_filename_paths_are_redacted(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            vault = Path(directory) / "vault"
            quoted = "extracted from \"/" + "Users/alice/My Vault/a.md\""
            prefixed = "linked path:/" + "home/alice/My Vault/b.md"
            windows_quoted = "copied \"C:" + "\\" + "Users\\alice\\My Vault\\c.md\""
            for index, source in enumerate((quoted, prefixed, windows_quoted)):
                write_note(
                    vault,
                    f"10-技术笔记/spaced-{index}.md",
                    {
                        "type": "knowledge",
                        "status": "active",
                        "title": "SpacedPathPair9182",
                        "project": "spaced-project",
                        "source_session": source,
                    },
                    f"body-{index}",
                )
            write_note(
                vault,
                "10-技术笔记/" + "C:" + "\\" + "Users\\alice\\expired.md",
                {
                    "type": "knowledge",
                    "status": "active",
                    "title": "ExpiredLeak9182",
                    "valid_to": "1990-01-01",
                },
                "old",
            )
            result = audit_vault(vault)
            encoded = json.dumps(result, ensure_ascii=False)
            groups = result["consolidation_candidates"]["cross_source_groups"]
            self.assertEqual(len(groups), 1)
            self.assertTrue(all("path:" in item for item in groups[0]["sources"]))
            self.assertNotIn("alice", encoded)
            self.assertNotIn("Users", encoded)
            self.assertNotIn("Vault", encoded)
            self.assertNotIn("path:/", encoded)
            expired = result["expired_by_valid_to"]
            self.assertEqual(expired["count"], 1)
            self.assertTrue(expired["sample"][0]["path"].startswith("path:"))

    def test_any_embedded_path_with_spaces_redacts_the_whole_field(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            vault = Path(directory) / "vault"
            generic = "copied from /mnt/Example Vault/source-g.md"
            escaped = "copied from /srv/My" + "\\" + " Dir/a.md"
            status_text = "active from /mnt/Example Vault/status-h.md"
            for index, source in enumerate((generic, escaped, "sessions/plain.md")):
                write_note(
                    vault,
                    f"10-技术笔记/generic-{index}.md",
                    {
                        "type": "knowledge",
                        "status": "active",
                        "title": "GenericSpacedPath9182",
                        "project": "generic-spaced-project",
                        "source_session": source,
                    },
                    f"body-{index}",
                )
            write_note(
                vault,
                "10-技术笔记/status-path.md",
                {
                    "type": "knowledge",
                    "status": status_text,
                    "title": "StatusPath9182",
                },
                "status",
            )
            result = audit_vault(vault)
            encoded = json.dumps(result, ensure_ascii=False)
            groups = result["consolidation_candidates"]["cross_source_groups"]
            self.assertEqual(len(groups), 1)
            self.assertEqual(len(groups[0]["sources"]), 3)
            self.assertTrue(any(item.startswith("session:path:") for item in groups[0]["sources"]))
            self.assertTrue(any(key.startswith("path:") for key in result["note_statuses"]))
            self.assertNotIn("Example", encoded)
            self.assertNotIn("Vault", encoded)
            self.assertNotIn("source-g.md", encoded)
            self.assertNotIn("status-h.md", encoded)
            self.assertNotIn("My Dir", encoded)
            self.assertNotIn("/mnt/", encoded)
            self.assertNotIn("/srv/", encoded)

    def test_local_midnight_expires_the_previous_calendar_day(self) -> None:
        local = dt.datetime(2026, 11, 26, 0, 30, tzinfo=dt.timezone(dt.timedelta(hours=8)))
        with tempfile.TemporaryDirectory() as directory:
            vault = Path(directory) / "vault"
            write_note(
                vault,
                "10-技术笔记/previous-day.md",
                {"type": "knowledge", "status": "active", "title": "PreviousDay9182", "valid_to": "2026-11-25"},
                "past",
            )
            write_note(
                vault,
                "10-技术笔记/local-today.md",
                {"type": "knowledge", "status": "active", "title": "LocalToday9182", "valid_to": "2026-11-26"},
                "today",
            )
            with patch.object(knowledge_audit, "_expiry_now", return_value=local):
                result = audit_vault(vault)
            observed = dt.datetime.fromisoformat(result["observed_at"])
            self.assertEqual(observed.utcoffset(), dt.timedelta(0))
            sample = [item["path"] for item in result["expired_by_valid_to"]["sample"]]
            self.assertEqual(sample, ["10-技术笔记/previous-day.md"])
            self.assertEqual(result["effective"]["eligible_for_default_retrieval"], 1)

    def test_file_uri_sources_are_redacted(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            vault = Path(directory) / "vault"
            uri = "file:///" + "Volumes/secret-vault/demo/note.md"
            write_note(
                vault,
                "10-技术笔记/uri-a.md",
                {
                    "type": "knowledge",
                    "status": "active",
                    "title": "FileUriPair9182",
                    "project": "uriproject",
                    "source_session": uri,
                },
                "a",
            )
            write_note(
                vault,
                "10-技术笔记/uri-b.md",
                {
                    "type": "knowledge",
                    "status": "active",
                    "title": "FileUriPair9182",
                    "project": "uriproject",
                    "source_session": "sessions/plain.md",
                },
                "b",
            )
            result = audit_vault(vault)
            encoded = json.dumps(result, ensure_ascii=False)
            groups = result["consolidation_candidates"]["cross_source_groups"]
            self.assertEqual(len(groups), 1)
            self.assertIn("session:" + knowledge_audit._path_digest(uri), groups[0]["sources"])
            self.assertNotIn("file://", encoded)
            self.assertNotIn("/" + "Volumes/secret-vault/demo/note.md", encoded)
            self.assertNotIn(str(vault), encoded)


class BenchmarkGateTests(unittest.TestCase):
    def test_capability_gate_does_not_consult_query_results(self) -> None:
        def explode(*args: object, **kwargs: object) -> list:
            raise AssertionError("capability gate consulted retrieval")

        with patch.object(akb, "search_notes", explode):
            gates = retrieval_benchmark.retrieval_capabilities()
        version = getattr(akb.search_index, "INDEX_SCHEMA_VERSION", 0)
        try:
            version = int(version)
        except (TypeError, ValueError):
            version = 0
        strict = bool(
            version >= 4
            and hasattr(akb.search_index, "note_is_expired")
            and hasattr(akb.search_index, "is_user_overview")
        )
        self.assertEqual(set(gates.values()), {strict})

    def test_excerpt_limit_and_strict_cases_fail_closed(self) -> None:
        self.assertTrue(retrieval_benchmark._excerpt_within_fill_budget("9" * 900))
        self.assertTrue(retrieval_benchmark._excerpt_within_fill_budget("9" * 899 + "…"))
        self.assertFalse(retrieval_benchmark._excerpt_within_fill_budget("9" * 901))
        self.assertFalse(retrieval_benchmark._excerpt_within_fill_budget("9" * 900 + "…"))
        filename = "qqw91828001.md"
        body = "9" * 900
        wrapped = (
            "<akb-recalled-context>\n### overview\n来源：10-技术笔记/"
            + filename + "\n" + body + "\n</akb-recalled-context>"
        )
        inner = retrieval_benchmark._strip_recall_wrapper(wrapped)
        index = retrieval_benchmark._filename_index(inner, filename)
        excerpt = retrieval_benchmark._excerpt_after_filename(inner, filename, index)
        self.assertEqual(excerpt, body)
        self.assertEqual(len(excerpt), 900)
        self.assertNotIn("akb-recalled-context", excerpt)
        longer = wrapped.replace(body, "9" * 901, 1)
        longer_inner = retrieval_benchmark._strip_recall_wrapper(longer)
        longer_excerpt = retrieval_benchmark._excerpt_after_filename(
            longer_inner, filename, retrieval_benchmark._filename_index(longer_inner, filename),
        )
        self.assertEqual(len(longer_excerpt), 901)
        self.assertFalse(retrieval_benchmark._excerpt_within_fill_budget(longer_excerpt))

        project = Path("/tmp/fill-project.md")
        overview = Path("/tmp/fill-overview.md")
        keep = Path("/tmp/session-keep.md")
        keep_b = Path("/tmp/session-keep-b.md")
        other = Path("/tmp/session-other.md")
        paths = {
            "fill-project": project,
            "fill-overview": overview,
            "session-keep": keep,
            "session-keep-b": keep_b,
            "session-other": other,
        }
        strict = {key: True for key in retrieval_benchmark.retrieval_capabilities()}
        expired = {
            "capability": "valid_to_filter",
            "expected": None,
            "unfiltered_expected": "expired-valid-to",
        }
        self.assertIsNone(retrieval_benchmark._expected_for_case(expired, strict))
        self.assertEqual(
            retrieval_benchmark._expected_for_case(expired, {key: False for key in strict}),
            "expired-valid-to",
        )
        self.assertFalse(retrieval_benchmark._case_passed(
            expired, None, ["expired-valid-to"], [{"path": project}], {"expired-valid-to": project}, strict,
        ))
        self.assertTrue(retrieval_benchmark._case_passed(
            expired, None, ["other-note"], [{"path": overview}], {"other-note": overview}, strict,
        ))
        self.assertTrue(retrieval_benchmark._case_passed(
            {"expected": "expired-valid-to", "include_inactive": True},
            "expired-valid-to",
            ["other-note", "expired-valid-to"],
            [{"path": overview}, {"path": project}],
            {"other-note": overview, "expired-valid-to": project},
            strict,
        ))
        self.assertFalse(retrieval_benchmark._case_passed(
            {"mode": "overview_fill"},
            "fill-project",
            ["fill-project", "fill-overview"],
            [{"path": project, "body": "9"}, {"path": overview, "body": "9" * 901}],
            paths,
            strict,
        ))
        self.assertTrue(retrieval_benchmark._case_passed(
            {"mode": "overview_fill"},
            "fill-project",
            ["fill-project", "fill-overview"],
            [{"path": project, "body": "9"}, {"path": overview, "body": "9" * 900}],
            paths,
            strict,
        ))
        self.assertFalse(retrieval_benchmark._case_passed(
            {"mode": "overview_fill"},
            "fill-project",
            ["fill-project"],
            [{"path": project, "body": "9"}],
            paths,
            strict,
        ))
        self.assertFalse(retrieval_benchmark._case_passed(
            {"mode": "source_session"},
            "session-keep",
            ["session-keep", "session-keep-b"],
            [{"path": keep}, {"path": keep_b}],
            paths,
            strict,
        ))
        self.assertTrue(retrieval_benchmark._case_passed(
            {"mode": "source_session"},
            "session-keep",
            ["session-keep", "session-other"],
            [{"path": keep}, {"path": other}],
            paths,
            strict,
        ))

    def test_exit_code_ignores_ranking_misses_and_fails_contract_misses(self) -> None:
        self.assertEqual(retrieval_benchmark.benchmark_exit_code({
            "special_cases": {"scope": {"pass_rate": 1}},
            "failures": [],
            "ranking_misses": [{"kind": "answerable"}],
        }), 0)
        self.assertEqual(retrieval_benchmark.benchmark_exit_code({
            "special_cases": {"expired_valid_to": {"pass_rate": 0.5}},
            "failures": [],
        }), 1)
        self.assertEqual(retrieval_benchmark.benchmark_exit_code({
            "special_cases": {"candidate_continuation": {"pass_rate": 1}},
            "failures": [{"kind": "candidate_continuation"}],
        }), 1)


if __name__ == "__main__":
    unittest.main()
