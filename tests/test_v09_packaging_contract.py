from __future__ import annotations

import io
from pathlib import Path
import re
import sys
import tarfile
import tempfile
import unittest
from unittest.mock import patch
import zipfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import akb_schema  # noqa: E402
import check_distribution  # noqa: E402

BACKSLASH = chr(92)


def posix_leak() -> str:
    return "/" + "Users" + "/alice/vault/note.md"


def volumes_leak() -> str:
    return "/" + "Volumes" + "/disk/private/note.md"


def windows_leak() -> str:
    return "C:" + BACKSLASH + "Users" + BACKSLASH + "alice" + BACKSLASH + "note.md"


def uppercase_drive_leak() -> str:
    return "Z:" + BACKSLASH + "build" + BACKSLASH + "project.txt"


def lowercase_drive_leak() -> str:
    return "d:" + BACKSLASH + "data" + BACKSLASH + "project.txt"


def cjk_volume_leak() -> str:
    return "/" + "Volumes/" + "资料盘" + "/project.txt"



class VersionSourceTests(unittest.TestCase):
    """The three declarations must agree with each other, never a literal."""

    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()

    def write_versions(self, project: str, init: str, schema: str) -> None:
        (self.root / "pyproject.toml").write_text(
            '[build-system]\nrequires = ["setuptools>=77"]\nbuild-backend = "setuptools.build_meta"\n\n'
            '[project]\nname = "demo-package"\nversion = "%s"\ndescription = "demo"\n\n'
            "[tool.setuptools]\ninclude-package-data = false\n" % project,
            encoding="utf-8",
        )
        (self.root / "__init__.py").write_text('__version__ = "%s"\n' % init, encoding="utf-8")
        scripts = self.root / "scripts"
        scripts.mkdir(exist_ok=True)
        (scripts / "akb_schema.py").write_text(
            'PACKAGE_VERSION = "%s"\n' % schema, encoding="utf-8",
        )

    def test_matching_triplet_returns_the_shared_version(self) -> None:
        self.write_versions("1.4.2", "1.4.2", "1.4.2")
        self.assertEqual(check_distribution.assert_version_consistency(self.root), "1.4.2")
        self.assertEqual(check_distribution.read_versions(self.root), {
            "pyproject.toml": "1.4.2",
            "__init__.py": "1.4.2",
            "scripts/akb_schema.py": "1.4.2",
        })

    def test_init_drift_is_rejected_with_all_three_sources(self) -> None:
        self.write_versions("1.4.2", "1.4.1", "1.4.2")
        with self.assertRaises(ValueError) as raised:
            check_distribution.assert_version_consistency(self.root)
        message = str(raised.exception)
        self.assertIn("三处版本号必须完全一致", message)
        self.assertIn("1.4.2", message)
        self.assertIn("1.4.1", message)

    def test_schema_drift_is_rejected(self) -> None:
        self.write_versions("2.0.0", "2.0.0", "2.0.1")
        with self.assertRaisesRegex(ValueError, r"三处版本号必须完全一致.*akb_schema"):
            check_distribution.assert_version_consistency(self.root)

    def test_missing_version_source_is_reported(self) -> None:
        self.write_versions("2.0.0", "2.0.0", "2.0.0")
        (self.root / "scripts" / "akb_schema.py").write_text("# no version\n", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "PACKAGE_VERSION"):
            check_distribution.assert_version_consistency(self.root)

    def test_legacy_helper_still_enforces_consistency(self) -> None:
        self.write_versions("3.1.0", "3.1.0", "3.0.9")
        with self.assertRaisesRegex(ValueError, "三处版本号必须完全一致"):
            check_distribution.assert_root_version_matches(self.root)

    def test_duplicate_version_declaration_is_rejected(self) -> None:
        self.write_versions("1.0.0", "1.0.0", "1.0.0")
        (self.root / "scripts" / "akb_schema.py").write_text(
            'PACKAGE_VERSION = "1.0.0"\nPACKAGE_VERSION = "9.9.9"\n', encoding="utf-8",
        )
        with self.assertRaisesRegex(ValueError, "重复声明版本"):
            check_distribution.assert_version_consistency(self.root)

    def test_repository_declarations_agree_without_literal_versions(self) -> None:
        version = check_distribution.assert_version_consistency(ROOT)
        self.assertEqual(version, akb_schema.PACKAGE_VERSION)
        pyproject = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
        self.assertRegex(
            pyproject, r'(?m)^version = "%s"$' % re.escape(akb_schema.PACKAGE_VERSION),
        )
        init_py = (ROOT / "__init__.py").read_text(encoding="utf-8")
        self.assertIn('__version__ = "%s"' % akb_schema.PACKAGE_VERSION, init_py)


class PackagingConfigTests(unittest.TestCase):

    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()

    def write_pyproject(self, include_package_data: bool = True) -> None:
        block = "include-package-data = false\n" if include_package_data else ""
        (self.root / "pyproject.toml").write_text(
            '[project]\nname = "demo-package"\nversion = "1.0.0"\n\n'
            "[tool.setuptools]\npackages = [\"akb_runtime\"]\n" + block,
            encoding="utf-8",
        )

    def test_manifest_must_exclude_every_present_private_directory(self) -> None:
        self.write_pyproject()
        for name in ("vault", ".distiller", ".poly-swarm"):
            (self.root / name).mkdir()
        (self.root / "config.json").write_text("{}\n", encoding="utf-8")
        (self.root / "MANIFEST.in").write_text("include README.md\n", encoding="utf-8")
        with self.assertRaises(ValueError) as raised:
            check_distribution.check_packaging_config(self.root)
        message = str(raised.exception)
        for expected in ("vault/", ".distiller/", ".poly-swarm/", "config.json"):
            self.assertIn(expected, message)

    def test_explicit_exclusions_satisfy_the_contract(self) -> None:
        self.write_pyproject()
        for name in ("vault", ".distiller", ".poly-swarm", ".codegraph", ".workbuddy"):
            (self.root / name).mkdir()
        (self.root / "config.json").write_text("{}\n", encoding="utf-8")
        (self.root / "distiller.json").write_text("{}\n", encoding="utf-8")
        (self.root / "MANIFEST.in").write_text(
            "include README.md\n"
            "recursive-exclude vault *\n"
            "recursive-exclude .distiller *\n"
            "recursive-exclude .poly-swarm *\n"
            "recursive-exclude .codegraph *\n"
            "recursive-exclude .workbuddy *\n"
            "exclude config.json distiller.json\n",
            encoding="utf-8",
        )
        self.assertIsNone(check_distribution.check_packaging_config(self.root))

    def test_absent_hidden_state_does_not_require_a_rule(self) -> None:
        self.write_pyproject()
        (self.root / "MANIFEST.in").write_text("include README.md\n", encoding="utf-8")
        self.assertIsNone(check_distribution.check_packaging_config(self.root))

    def test_package_data_sweep_must_be_disabled(self) -> None:
        self.write_pyproject(include_package_data=False)
        (self.root / "MANIFEST.in").write_text("include README.md\n", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "include-package-data"):
            check_distribution.check_packaging_config(self.root)

    def test_plain_exclude_of_a_directory_does_not_cover_nested_files(self) -> None:
        self.write_pyproject()
        (self.root / "vault").mkdir()
        (self.root / "vault" / "note.md").write_text("secret\n", encoding="utf-8")
        (self.root / "vault" / ".distiller").mkdir()
        (self.root / "MANIFEST.in").write_text(
            "include README.md\nexclude vault\n", encoding="utf-8",
        )
        with self.assertRaisesRegex(ValueError, "vault/"):
            check_distribution.check_packaging_config(self.root)

    def test_prune_or_recursive_star_satisfies_directory_exclusion(self) -> None:
        self.write_pyproject()
        for name in ("vault", ".distiller"):
            (self.root / name).mkdir()
        (self.root / "MANIFEST.in").write_text(
            "prune vault\nrecursive-exclude .distiller *\n", encoding="utf-8",
        )
        self.assertIsNone(check_distribution.check_packaging_config(self.root))

    def test_partial_recursive_pattern_is_not_full_coverage(self) -> None:
        self.write_pyproject()
        (self.root / "vault").mkdir()
        (self.root / "MANIFEST.in").write_text(
            "recursive-exclude vault *.md\n", encoding="utf-8",
        )
        with self.assertRaisesRegex(ValueError, "vault/"):
            check_distribution.check_packaging_config(self.root)

    def test_exclude_entry_still_satisfies_file_rule(self) -> None:
        self.write_pyproject()
        (self.root / "config.json").write_text("{}\n", encoding="utf-8")
        (self.root / "MANIFEST.in").write_text("exclude config.json\n", encoding="utf-8")
        self.assertIsNone(check_distribution.check_packaging_config(self.root))

    def test_graft_after_prune_reintroduces_the_directory(self) -> None:
        self.write_pyproject()
        (self.root / "vault").mkdir()
        (self.root / "vault" / "note.md").write_text("secret\n", encoding="utf-8")
        (self.root / "MANIFEST.in").write_text(
            "prune vault\ngraft vault\n", encoding="utf-8",
        )
        with self.assertRaisesRegex(ValueError, "vault/"):
            check_distribution.check_packaging_config(self.root)

    def test_include_inside_pruned_directory_reintroduces_it(self) -> None:
        self.write_pyproject()
        (self.root / "vault").mkdir()
        (self.root / "MANIFEST.in").write_text(
            "prune vault\ninclude vault/note.md\n", encoding="utf-8",
        )
        with self.assertRaisesRegex(ValueError, "vault/"):
            check_distribution.check_packaging_config(self.root)

    def test_recursive_include_after_prune_reintroduces_the_directory(self) -> None:
        self.write_pyproject()
        (self.root / "vault").mkdir()
        (self.root / "MANIFEST.in").write_text(
            "recursive-exclude vault *\nrecursive-include vault *\n", encoding="utf-8",
        )
        with self.assertRaisesRegex(ValueError, "vault/"):
            check_distribution.check_packaging_config(self.root)

    def test_later_prune_wins_over_earlier_graft(self) -> None:
        self.write_pyproject()
        (self.root / "vault").mkdir()
        (self.root / "MANIFEST.in").write_text(
            "graft vault\nprune vault\n", encoding="utf-8",
        )
        self.assertIsNone(check_distribution.check_packaging_config(self.root))

    def make_private_vault(self) -> None:
        (self.root / "vault" / "inner").mkdir(parents=True, exist_ok=True)
        (self.root / "vault" / "note.md").write_text("secret\n", encoding="utf-8")
        (self.root / "vault" / "inner" / "page.md").write_text("secret\n", encoding="utf-8")

    def test_recursive_include_partial_pattern_reintroduces_directory(self) -> None:
        self.write_pyproject()
        self.make_private_vault()
        (self.root / "MANIFEST.in").write_text(
            "prune vault\nrecursive-include vault *.md\n", encoding="utf-8",
        )
        with self.assertRaisesRegex(ValueError, "vault"):
            check_distribution.check_packaging_config(self.root)

    def test_global_include_reintroduces_directory(self) -> None:
        self.write_pyproject()
        self.make_private_vault()
        (self.root / "MANIFEST.in").write_text(
            "prune vault\nglobal-include *.md\n", encoding="utf-8",
        )
        with self.assertRaisesRegex(ValueError, "vault"):
            check_distribution.check_packaging_config(self.root)

    def test_graft_or_include_subpath_reintroduces_directory(self) -> None:
        for rule in ("graft vault/inner", "include vault/inner/page.md"):
            with self.subTest(rule=rule):
                self.write_pyproject()
                self.make_private_vault()
                (self.root / "MANIFEST.in").write_text(
                    "prune vault\n" + rule + "\n", encoding="utf-8",
                )
                with self.assertRaisesRegex(ValueError, "vault"):
                    check_distribution.check_packaging_config(self.root)

    def test_synthetic_filelist_replay_catches_reintroduction(self) -> None:
        self.write_pyproject()
        self.make_private_vault()
        (self.root / "MANIFEST.in").write_text(
            "prune vault\nrecursive-include vault *.md\n", encoding="utf-8",
        )
        leftovers = check_distribution._filelist_leftovers(self.root)
        if leftovers is None:
            self.skipTest("FileList 不可用")
        self.assertIn("vault/note.md", leftovers)
        self.assertIn("vault/inner/page.md", leftovers)

    def test_repository_filelist_replay_keeps_private_state_out(self) -> None:
        leftovers = check_distribution._filelist_leftovers(ROOT)
        if leftovers is None:
            self.skipTest("FileList 不可用")
        self.assertEqual(leftovers, [])

    def test_recursive_include_glob_directory_pattern_reintroduces_directory(self) -> None:
        self.write_pyproject()
        self.make_private_vault()
        (self.root / "vault" / "notes.json").write_text("{}\n", encoding="utf-8")
        (self.root / "MANIFEST.in").write_text(
            "prune vault\nrecursive-include v* *.json\n", encoding="utf-8",
        )
        with self.assertRaisesRegex(ValueError, "vault"):
            check_distribution.check_packaging_config(self.root)

    def test_include_wildcard_reintroduces_private_config_files(self) -> None:
        self.write_pyproject()
        (self.root / "config.json").write_text("{}\n", encoding="utf-8")
        (self.root / "distiller.json").write_text("{}\n", encoding="utf-8")
        (self.root / "MANIFEST.in").write_text(
            "exclude config.json distiller.json\ninclude *.json\n", encoding="utf-8",
        )
        with self.assertRaisesRegex(ValueError, "config.json"):
            check_distribution.check_packaging_config(self.root)

    def test_filelist_replay_uses_real_private_paths(self) -> None:
        self.write_pyproject()
        self.make_private_vault()
        (self.root / "vault" / "notes.json").write_text("{}\n", encoding="utf-8")
        (self.root / "MANIFEST.in").write_text(
            "prune vault\nrecursive-include v* *.json\n", encoding="utf-8",
        )
        leftovers = check_distribution._filelist_leftovers(self.root)
        if leftovers is None:
            self.skipTest("FileList 不可用")
        self.assertIn("vault/notes.json", leftovers)

    def test_fallback_state_replay_blocks_wildcards_without_filelist(self) -> None:
        cases = (
            ("recursive-include v* *.json", {"vault/notes.json": "{}\n"}),
            ("include *.json", {"config.json": "{}\n", "distiller.json": "{}\n"}),
        )
        for rule, files in cases:
            with self.subTest(rule=rule), patch.object(
                check_distribution, "_filelist_leftovers", lambda root=None: None,
            ):
                self.write_pyproject()
                for relative, body in files.items():
                    path = self.root / relative
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_text(body, encoding="utf-8")
                (self.root / "MANIFEST.in").write_text(
                    "prune vault\nexclude config.json distiller.json\n" + rule + "\n",
                    encoding="utf-8",
                )
                with self.assertRaises(ValueError):
                    check_distribution.check_packaging_config(self.root)

    def test_backslash_continuation_is_merged_before_checks(self) -> None:
        self.write_pyproject()
        (self.root / "config.json").write_text("{}\n", encoding="utf-8")
        (self.root / "distiller.json").write_text("{}\n", encoding="utf-8")
        (self.root / "MANIFEST.in").write_text(
            "exclude config.json distiller.json\ninclude \\\n*.json\n", encoding="utf-8",
        )
        self.assertEqual(check_distribution._manifest_lines(self.root), [
            "exclude config.json distiller.json",
            "include *.json",
        ])
        with self.assertRaisesRegex(ValueError, "config.json"):
            check_distribution.check_packaging_config(self.root)

    def test_inline_comment_continuation_is_merged(self) -> None:
        self.write_pyproject()
        (self.root / "config.json").write_text("{}\n", encoding="utf-8")
        (self.root / "distiller.json").write_text("{}\n", encoding="utf-8")
        (self.root / "MANIFEST.in").write_text(
            "exclude config.json distiller.json\ninclude \\ # JSON files\n    *.json\n",
            encoding="utf-8",
        )
        merged = [" ".join(line.split()) for line in check_distribution._manifest_lines(self.root)]
        self.assertEqual(merged, ["exclude config.json distiller.json", "include *.json"])
        with self.assertRaisesRegex(ValueError, "config.json"):
            check_distribution.check_packaging_config(self.root)

    def test_comment_line_between_continuation_is_ignored(self) -> None:
        self.write_pyproject()
        (self.root / "config.json").write_text("{}\n", encoding="utf-8")
        (self.root / "distiller.json").write_text("{}\n", encoding="utf-8")
        (self.root / "MANIFEST.in").write_text(
            "exclude config.json distiller.json\ninclude \\\n# JSON only\n*.json\n",
            encoding="utf-8",
        )
        merged = [" ".join(line.split()) for line in check_distribution._manifest_lines(self.root)]
        self.assertEqual(merged, ["exclude config.json distiller.json", "include *.json"])
        with self.assertRaisesRegex(ValueError, "config.json"):
            check_distribution.check_packaging_config(self.root)

    def test_continuation_collapses_indentation(self) -> None:
        self.write_pyproject()
        (self.root / "config.json").write_text("{}\n", encoding="utf-8")
        (self.root / "distiller.json").write_text("{}\n", encoding="utf-8")
        (self.root / "MANIFEST.in").write_text(
            "exclude config.json distiller.json\ninclude *.\\\n    json\n", encoding="utf-8",
        )
        self.assertEqual(check_distribution._manifest_lines(self.root), [
            "exclude config.json distiller.json",
            "include *.json",
        ])
        with self.assertRaisesRegex(ValueError, "config.json"):
            check_distribution.check_packaging_config(self.root)

    def test_manifest_parser_matches_text_file(self) -> None:
        try:
            from distutils.text_file import TextFile
        except ImportError:  # pragma: no cover - depends on the interpreter
            self.skipTest("TextFile 不可用")
        fixtures = (
            "exclude config.json distiller.json\ninclude \\ # JSON files\n    *.json\n",
            "exclude config.json distiller.json\ninclude \\\n# note\n*.json\n",
            "prune vault\ninclude \\\n\n*.json\n",
            "include a\\#b.md\n",
            "include README.md\nexclude config.json\n",
            "include *.\\\n    json\n",
        )
        for body in fixtures:
            with self.subTest(body=body):
                (self.root / "MANIFEST.in").write_text(body, encoding="utf-8")
                expected = []
                reader = TextFile(
                    filename=str(self.root / "MANIFEST.in"), strip_comments=1,
                    skip_blanks=1, rstrip_ws=1, join_lines=1, collapse_join=1,
                )
                try:
                    while True:
                        line = reader.readline()
                        if line is None:
                            break
                        expected.append(line.strip())
                finally:
                    reader.close()
                self.assertEqual(check_distribution._manifest_lines(self.root), expected)

    def test_repository_manifest_excludes_tracked_private_state(self) -> None:
        self.assertIsNone(check_distribution.check_packaging_config(ROOT))


class ArtifactTests(unittest.TestCase):

    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        (self.root / "dist").mkdir()

    def write_wheel(self, extra: "dict" = None, omit_required: bool = False) -> Path:
        wheel = self.root / "dist" / "demo_package-1.0.0-py3-none-any.whl"
        contents = {} if omit_required else {
            name: "placeholder\n" for name in check_distribution.REQUIRED_WHEEL_FILES
        }
        contents.update(extra or {})
        with zipfile.ZipFile(str(wheel), "w") as archive:
            for name, payload in contents.items():
                archive.writestr(name, payload)
        return wheel

    def write_sdist(self, members: "dict") -> Path:
        sdist = self.root / "dist" / "demo_package-1.0.0.tar.gz"
        with tarfile.open(str(sdist), "w:gz") as archive:
            if "demo_package-1.0.0/README.md" not in members:
                payload = b"safe\n"
                info = tarfile.TarInfo("demo_package-1.0.0/README.md")
                info.size = len(payload)
                archive.addfile(info, io.BytesIO(payload))
            for name, member in members.items():
                data = member.encode("utf-8") if isinstance(member, str) else member
                info = tarfile.TarInfo(name)
                info.size = len(data)
                archive.addfile(info, io.BytesIO(data))
        return sdist

    def write_symlink_sdist(self, name: str, linkname: str) -> Path:
        sdist = self.root / "dist" / "demo_package-1.0.0.tar.gz"
        with tarfile.open(str(sdist), "w:gz") as archive:
            link = tarfile.TarInfo(name)
            link.type = tarfile.SYMTYPE
            link.linkname = linkname
            archive.addfile(link)
            payload = b"safe\n"
            info = tarfile.TarInfo("demo_package-1.0.0/README.md")
            info.size = len(payload)
            archive.addfile(info, io.BytesIO(payload))
        return sdist

    def test_wheel_rejects_runtime_state_and_private_config(self) -> None:
        cases = (
            ("akb_runtime/runtime/state.sqlite3", ".sqlite3"),
            ("akb_runtime/runtime/notes.lock", ".lock"),
            ("akb_runtime/config.json", "本机配置"),
            ("akb_runtime/distiller.json", "本机配置"),
            ("akb_runtime/.distiller/queue.json", "私有或运行态目录"),
            ("akb_runtime/.poly-swarm/worktrees/x.md", "私有或运行态目录"),
            ("akb_runtime/vault/note.md", "私有或运行态目录"),
            ("akb_runtime/tests/test_leak.py", "tests"),
        )
        for name, expected in cases:
            with self.subTest(name=name):
                wheel = self.write_wheel(extra={name: "x\n"})
                with self.assertRaises(ValueError) as raised:
                    check_distribution.assert_artifact_clean(wheel)
                self.assertIn(expected, str(raised.exception))
                wheel.unlink()

    def test_wheel_rejects_embedded_private_paths(self) -> None:
        leaked = str(Path("/") / "Users" / "example" / "vault" / "note.md")
        wheel = self.write_wheel(extra={
            "akb_runtime/scripts/leak.py": 'PATH = "%s"\n' % leaked,
        })
        with self.assertRaisesRegex(ValueError, "泄露本机路径"):
            check_distribution.assert_artifact_clean(wheel)

    def test_wheel_rejects_absolute_member_names(self) -> None:
        cases = (
            (posix_leak(), "绝对路径成员名"),
            (volumes_leak(), "绝对路径成员名"),
            (windows_leak(), "Windows 盘符"),
            ("D:/data/private/note.md", "Windows 盘符"),
            ("//server/share/note.md", "UNC"),
        )
        for name, expected in cases:
            with self.subTest(name=name):
                wheel = self.write_wheel(extra={name: "x\n"})
                with self.assertRaises(ValueError) as raised:
                    check_distribution.assert_artifact_clean(wheel)
                self.assertIn(expected, str(raised.exception))
                wheel.unlink()

    def test_sdist_rejects_absolute_member_name(self) -> None:
        sdist = self.write_sdist({
            "demo_package-1.0.0/README.md": "safe\n",
            posix_leak(): "x\n",
        })
        with self.assertRaisesRegex(ValueError, "绝对路径成员名"):
            check_distribution.assert_artifact_clean(sdist)

    def test_directory_entries_are_checked(self) -> None:
        wheel = self.write_wheel(extra={posix_leak().rsplit("/", 1)[0] + "/": ""})
        with self.assertRaisesRegex(ValueError, "绝对路径成员名"):
            check_distribution.assert_artifact_clean(wheel)

    def test_symlink_members_are_checked(self) -> None:
        linked = self.write_symlink_sdist("demo_package-1.0.0/link", posix_leak())
        with self.assertRaisesRegex(ValueError, "符号链接目标"):
            check_distribution.assert_artifact_clean(linked)
        linked.unlink()

        named = self.write_symlink_sdist(posix_leak(), "note.md")
        with self.assertRaisesRegex(ValueError, "绝对路径成员名"):
            check_distribution.assert_artifact_clean(named)

    def test_windows_drives_and_non_ascii_segments_are_rejected(self) -> None:
        for label, leak in (
            ("uppercase-drive", uppercase_drive_leak()),
            ("lowercase-drive", lowercase_drive_leak()),
            ("cjk-volume", cjk_volume_leak()),
        ):
            with self.subTest(label=label, kind="wheel"):
                wheel = self.write_wheel(extra={"akb_runtime/notes.log": "head\n" + leak + "\n"})
                with self.assertRaisesRegex(ValueError, "泄露本机路径"):
                    check_distribution.assert_artifact_clean(wheel)
                wheel.unlink()
            with self.subTest(label=label, kind="sdist"):
                sdist = self.write_sdist({"demo_package-1.0.0/notes.log": "head\n" + leak + "\n"})
                with self.assertRaisesRegex(ValueError, "泄露本机路径"):
                    check_distribution.assert_artifact_clean(sdist)
                sdist.unlink()

    def test_text_larger_than_one_mebibyte_is_fully_scanned(self) -> None:
        filler = "safe line\n" * (1024 * 1024 // 10 + 500)
        lowercase_windows = "c:" + BACKSLASH + "Users" + BACKSLASH + "alice" + BACKSLASH + "note.md"
        for label, leak in (
            ("posix", posix_leak()),
            ("volumes", volumes_leak()),
            ("cjk-volume", cjk_volume_leak()),
            ("windows", windows_leak()),
            ("windows-lowercase", lowercase_windows),
            ("uppercase-drive", uppercase_drive_leak()),
            ("lowercase-drive", lowercase_drive_leak()),
        ):
            with self.subTest(label=label, kind="wheel"):
                wheel = self.write_wheel(extra={"akb_runtime/big.log": filler + leak + "\n"})
                with self.assertRaisesRegex(ValueError, "泄露本机路径"):
                    check_distribution.assert_artifact_clean(wheel)
                wheel.unlink()
            with self.subTest(label=label, kind="sdist"):
                sdist = self.write_sdist({
                    "demo_package-1.0.0/big.log": filler + leak + "\n",
                })
                with self.assertRaisesRegex(ValueError, "泄露本机路径"):
                    check_distribution.assert_artifact_clean(sdist)
                sdist.unlink()

    def test_leak_straddling_a_scan_chunk_boundary_is_detected(self) -> None:
        boundary = check_distribution.SCAN_CHUNK_BYTES
        marker = "/" + "Volumes/disk/private.txt"
        payload = "a" * (boundary - 4) + marker
        start = payload.index(marker)
        self.assertLess(start, boundary)
        self.assertGreater(start + len(marker), boundary)
        wheel = self.write_wheel(extra={"akb_runtime/boundary.log": payload})
        with self.assertRaisesRegex(ValueError, "泄露本机路径"):
            check_distribution.assert_artifact_clean(wheel)

    def test_windows_leak_straddling_a_scan_chunk_boundary_is_detected(self) -> None:
        boundary = check_distribution.SCAN_CHUNK_BYTES
        marker = "C:" + BACKSLASH + "Users" + BACKSLASH + "alice"
        payload = "a" * (boundary - 3) + "\n" + marker
        start = payload.index(marker)
        self.assertLess(start, boundary)
        self.assertGreater(start + len(marker), boundary)
        wheel = self.write_wheel(extra={"akb_runtime/boundary.log": payload})
        with self.assertRaisesRegex(ValueError, "泄露本机路径"):
            check_distribution.assert_artifact_clean(wheel)

    def test_large_clean_member_still_passes(self) -> None:
        wheel = self.write_wheel(extra={"akb_runtime/big.log": "safe line\n" * 200000})
        self.assertIsNone(check_distribution.assert_artifact_clean(wheel))

    def test_regex_escape_text_is_not_flagged_as_a_windows_path(self) -> None:
        payload = (
            'pattern = r"(?ms)^  %s:' + BACKSLASH + "s*$" + BACKSLASH + "n(.*?)" + BACKSLASH + 'Z"'
        )
        wheel = self.write_wheel(extra={"akb_runtime/scripts/safe_regex.py": payload + "\n"})
        self.assertIsNone(check_distribution.assert_artifact_clean(wheel))

    def test_wheel_missing_runtime_files_is_rejected(self) -> None:
        wheel = self.write_wheel(omit_required=True, extra={"akb_runtime/__init__.py": "\n"})
        with self.assertRaisesRegex(ValueError, "缺少运行时文件"):
            check_distribution.assert_artifact_clean(wheel)

    def test_clean_wheel_passes_and_is_counted(self) -> None:
        wheel = self.write_wheel(extra={"akb_runtime/README.md": "safe\n"})
        self.assertIsNone(check_distribution.assert_artifact_clean(wheel))
        self.assertEqual(check_distribution.check_artifacts(self.root), 1)

    def test_sdist_rejects_private_state_but_allows_tests(self) -> None:
        dirty = self.write_sdist({
            "demo_package-1.0.0/README.md": "safe\n",
            "demo_package-1.0.0/vault/note.md": "secret\n",
        })
        with self.assertRaisesRegex(ValueError, "私有或运行态目录"):
            check_distribution.assert_artifact_clean(dirty)
        dirty.unlink()

        clean = self.write_sdist({
            "demo_package-1.0.0/README.md": "safe\n",
            "demo_package-1.0.0/tests/test_demo.py": "pass\n",
            "demo_package-1.0.0/scripts/akb.py": "pass\n",
        })
        self.assertIsNone(check_distribution.assert_artifact_clean(clean))

    def test_missing_dist_directory_is_not_an_error(self) -> None:
        empty = self.root / "empty"
        empty.mkdir()
        self.assertEqual(check_distribution.check_artifacts(empty), 0)

    def test_wheel_required_but_only_sdist_present(self) -> None:
        self.write_sdist({"demo_package-1.0.0/README.md": "safe\n"})
        with self.assertRaisesRegex(ValueError, "Expected at least one wheel"):
            check_distribution.check_artifacts(self.root)


class WorkflowContractTests(unittest.TestCase):

    def workflow_text(self) -> str:
        return (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")

    def job_block(self, text: str, name: str) -> str:
        match = re.search(r"(?ms)^  %s:\s*$\n(.*?)(?=^  \S|\Z)" % re.escape(name), text)
        self.assertIsNotNone(match, "缺少 CI job: " + name)
        return match.group(1)

    def test_linux_job_is_retained(self) -> None:
        text = self.workflow_text()
        self.assertIn("ubuntu-latest", text)
        self.assertIn("scripts/run_tests.py", self.job_block(text, "test"))

    def test_macos_job_covers_python_matrix_node_and_full_verification(self) -> None:
        block = self.job_block(self.workflow_text(), "macos")
        self.assertIn("macos-latest", block)
        self.assertIn('"3.9"', block)
        self.assertTrue('"3.13"' in block or '"3.14"' in block)
        self.assertIn('node-version: "22"', block)
        for script in (
            "scripts/run_tests.py",
            "scripts/validate_lifecycle.py",
            "scripts/retrieval_benchmark.py",
            "scripts/check_distribution.py",
        ):
            self.assertIn(script, block)


if __name__ == "__main__":
    unittest.main()
