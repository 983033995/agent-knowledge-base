"""Verify version consistency and reject private data in distributions."""
from __future__ import annotations

import contextlib
import fnmatch
import io
import os
from pathlib import Path
import re
import tarfile
import zipfile

ROOT = Path(__file__).resolve().parents[1]

# Version sources: every published artifact must agree on exactly one number.
VERSION_SOURCES = (
    ("pyproject.toml", "pyproject.toml [project].version"),
    ("__init__.py", "根 __init__.py __version__"),
    ("scripts/akb_schema.py", "scripts/akb_schema.py PACKAGE_VERSION"),
)

REQUIRED_WHEEL_FILES = frozenset({
    "akb_runtime/scripts/akb.py",
    "akb_runtime/scripts/distiller.py",
    "akb_runtime/scripts/search_index.py",
    "akb_runtime/akb_launcher.py",
    "akb_runtime/config.example.json",
    "akb_runtime/distiller.example.json",
})

FORBIDDEN_DIRECTORIES = frozenset({
    "vault",
    ".distiller",
    ".poly-swarm",
    ".codegraph",
    ".workbuddy",
    "__pycache__",
    ".venv",
    ".git",
    ".idea",
})

FORBIDDEN_NAMES = frozenset({"config.json", "distiller.json"})

FORBIDDEN_SUFFIXES = (
    ".sqlite3",
    ".sqlite3-journal",
    ".sqlite3-wal",
    ".sqlite3-shm",
    ".lock",
)

# Absolute local paths that must never be baked into a published artifact.
# Byte patterns keep the scan independent of decoding and streaming chunk size.
# Segments accept non-ASCII bytes, so translated mount or account names are
# still caught. Windows forms need a word boundary and a nested component so
# source escapes such as "s:\\s*$" or "ERROR:\\nRetry" are not flagged.
# Roots are assembled from parts so this module never contains a literal
# absolute path that would flag its own wheel.
POSIX_SEGMENT = rb"[^\x00\r\n\t /\\]+"
_USER_ROOT = b"/" + b"Users" + b"/"
_VOLUME_ROOT = b"/" + b"Volumes" + b"/"
_HOME_ROOT = b"/" + b"home" + b"/"
PRIVATE_PATH_PATTERNS = (
    re.compile(_USER_ROOT + POSIX_SEGMENT),
    re.compile(_VOLUME_ROOT + POSIX_SEGMENT),
    re.compile(_HOME_ROOT + POSIX_SEGMENT),
    re.compile(rb'(?<![A-Za-z0-9_])[A-Z]:\\+(?:[^\x00\r\n\\/:*?"<>|]+\\)+'),
    re.compile(
        rb"(?<![A-Za-z0-9_])[A-Za-z]:\\+"
        rb"(?i:users|windows|program files|appdata|documents|desktop|temp|data|work|repo|code)\\+"
    ),
)

ABSOLUTE_MEMBER_PATTERN = re.compile(r"(?i)^[a-z]:[\\/]")

# Root-level private directories that MANIFEST.in must exclude when present.
MANIFEST_EXCLUDED_DIRECTORIES = (
    "vault",
    ".distiller",
    ".poly-swarm",
    ".codegraph",
    ".workbuddy",
)

# Archives are streamed in overlapping chunks: no file is skipped for its size.
SCAN_CHUNK_BYTES = 1024 * 1024
SCAN_OVERLAP_BYTES = 4096

# Upper bound when enumerating real files inside private directories.
PRIVATE_SCAN_LIMIT = 5000


def _has_wildcard(value: str) -> bool:
    return any(token in value for token in ("*", "?", "["))


def _unique_match(pattern: str, text: str, label: str) -> str:
    found = list(re.finditer(pattern, text))
    if not found:
        raise ValueError(label + " 缺少版本声明")
    if len(found) > 1:
        raise ValueError(label + " 重复声明版本，无法确定唯一版本")
    return found[0].group(1)


def _project_version(text: str) -> str:
    section = re.search(r"(?ms)^\[project\]\s*$(.*?)(?=^\[|\Z)", text)
    if section is None:
        raise ValueError("pyproject.toml 缺少 [project]")
    return _unique_match(
        r'(?m)^version\s*=\s*["\']([^"\']+)["\']', section.group(1),
        "pyproject.toml [project].version",
    )


def _init_version(text: str) -> str:
    return _unique_match(
        r'(?m)^__version__\s*=\s*["\']([^"\']+)["\']', text, "根 __init__.py __version__",
    )


def _schema_version(text: str) -> str:
    return _unique_match(
        r'(?m)^PACKAGE_VERSION\s*=\s*["\']([^"\']+)["\']', text,
        "scripts/akb_schema.py PACKAGE_VERSION",
    )


def read_versions(root: Path = ROOT) -> "dict":
    """Return the three version declarations keyed by relative source path."""
    readers = {
        "pyproject.toml": _project_version,
        "__init__.py": _init_version,
        "scripts/akb_schema.py": _schema_version,
    }
    versions = {}
    for relative, _label in VERSION_SOURCES:
        path = Path(root) / relative
        if not path.is_file():
            raise ValueError("缺少版本源文件: " + relative)
        versions[relative] = readers[relative](path.read_text(encoding="utf-8"))
    return versions


def assert_version_consistency(root: Path = ROOT) -> str:
    """Require pyproject, __init__ and akb_schema to declare one version."""
    versions = read_versions(root)
    distinct = sorted(set(versions.values()))
    if len(distinct) != 1:
        detail = ", ".join(
            "%s=%s" % (relative, versions[relative]) for relative, _label in VERSION_SOURCES
        )
        raise ValueError("三处版本号必须完全一致: " + detail)
    return distinct[0]


def assert_root_version_matches(root: Path = ROOT) -> None:
    """Backward-compatible entry point used by earlier contract tests."""
    assert_version_consistency(root)


def _strip_manifest_comment(line: str) -> str:
    """Drop an unescaped ``#`` comment, matching distutils.text_file rules."""
    position = line.find("#")
    if position == -1:
        return line
    if position == 0 or line[position - 1] != "\\":
        return line[:position]
    return line.replace("\\#", "#")


def _manifest_lines(root: Path) -> "list":
    """Return logical MANIFEST.in commands like TextFile(join_lines, strip_comments).

    Each physical line has its comment removed before continuation handling.
    A comment-only line is skipped before joining and keeps a pending join
    alive, while a blank line joins into the pending text and ends it. The
    continuation line is lstripped first (collapse_join), matching
    distutils.text_file.TextFile as used by setuptools.
    """
    path = Path(root) / "MANIFEST.in"
    if not path.is_file():
        raise ValueError("缺少 MANIFEST.in")
    lines = []
    pending = None
    for raw in path.read_text(encoding="utf-8").splitlines(True):
        line = raw
        if "#" in line:
            line = _strip_manifest_comment(line)
            if line.strip() == "":
                continue
        if pending is not None:
            line = pending + line.lstrip()
            pending = None
        line = line.rstrip()
        if line == "":
            continue
        if line.endswith("\\"):
            pending = line[:-1]
            continue
        command = line.strip()
        if command:
            lines.append(command)
    if pending is not None:
        command = pending.strip()
        if command:
            lines.append(command)
    return lines


def _normalize_template_path(value: str) -> str:
    return value.replace("\\", "/").strip().strip("/")


def _targets_directory(excluded: str, target: str) -> bool:
    """True when ``target`` would pull content back under ``excluded``."""
    normalized = _normalize_template_path(target)
    if normalized in ("", ".", "*", "./*"):
        return True
    head = normalized.split("/", 1)[0]
    if fnmatch.fnmatchcase(excluded, normalized) or fnmatch.fnmatchcase(excluded, head):
        return True
    root = head.rstrip("*")
    if not root or root == ".":
        return True
    return (
        normalized == excluded
        or normalized.startswith(excluded + "/")
        or excluded.startswith(normalized + "/")
        or root == excluded
    )


def _private_candidates(root: Path = ROOT) -> "list":
    """Read-only list of real and representative private paths under ``root``."""
    root = Path(root)
    candidates = set()
    for name in MANIFEST_EXCLUDED_DIRECTORIES:
        for synthetic in ("note.md", "notes.json", "state.sqlite3", "queue.lock", "inner/page.md"):
            candidates.add(name + "/" + synthetic)
        base = root / name
        if not base.is_dir():
            continue
        count = 0
        for directory, subdirectories, filenames in os.walk(str(base), followlinks=False):
            subdirectories.sort()
            for filename in sorted(filenames):
                try:
                    relative = Path(directory, filename).relative_to(root).as_posix()
                except ValueError:
                    continue
                candidates.add(relative)
                count += 1
                if count >= PRIVATE_SCAN_LIMIT:
                    break
            if count >= PRIVATE_SCAN_LIMIT:
                break
    for name in sorted(FORBIDDEN_NAMES):
        candidates.add(name)
    return sorted(candidates)


def _manifest_rules(root: Path = ROOT) -> "tuple":
    """Replay MANIFEST.in in order and report directories still excluded.

    Commands apply sequentially: ``prune`` or ``recursive-exclude <dir> *``
    excludes a directory. Any later ``graft``, ``include``, ``global-include``
    or ``recursive-include`` whose pattern can pull back a private path marks
    the directory as re-included. ``exclude vault`` only removes the entry
    named ``vault`` and never covers ``vault/note.md``.
    """
    root = Path(root)
    candidates = _private_candidates(root)
    dir_state = {}
    file_state = {}

    def _mark_files(pattern: str) -> None:
        normalized = _normalize_template_path(pattern)
        if normalized in ("", ".", "./*"):
            for name in list(file_state):
                file_state[name] = "included"
            for name in list(dir_state):
                dir_state[name] = "reintroduced"
            return
        for name in list(file_state):
            if fnmatch.fnmatchcase(name, normalized):
                file_state[name] = "included"
        for candidate in candidates:
            base = candidate.rsplit("/", 1)[-1]
            if not (fnmatch.fnmatchcase(candidate, normalized) or fnmatch.fnmatchcase(base, normalized)):
                continue
            for name in list(dir_state):
                if candidate.startswith(name + "/"):
                    dir_state[name] = "reintroduced"

    def _include(target: str) -> None:
        for name in list(dir_state):
            if _targets_directory(name, target):
                dir_state[name] = "reintroduced"
        _mark_files(target)

    for line in _manifest_lines(root):
        tokens = [token.strip("'\"") for token in line.split()]
        command = tokens[0].casefold()
        arguments = tokens[1:]
        if command == "prune" and arguments:
            dir_state[_normalize_template_path(arguments[0])] = "excluded"
        elif command == "recursive-exclude":
            if len(arguments) > 1 and "*" in arguments[1:]:
                dir_state[_normalize_template_path(arguments[0])] = "excluded"
        elif command == "global-exclude":
            for argument in arguments:
                file_state[_normalize_template_path(argument)] = "excluded"
        elif command == "global-include":
            _include("*")
        elif command == "recursive-include" and arguments:
            _include(arguments[0])
        elif command == "graft" and arguments:
            _include(arguments[0])
        elif command == "exclude":
            for argument in arguments:
                file_state[_normalize_template_path(argument)] = "excluded"
        elif command == "include":
            for argument in arguments:
                if "/" in argument or argument in dir_state or _has_wildcard(argument):
                    _include(argument)
                else:
                    file_state[_normalize_template_path(argument)] = "included"

    directories = {name for name, state in dir_state.items() if state == "excluded"}
    reintroduced = {name for name, state in dir_state.items() if state == "reintroduced"}
    files = {name for name, state in file_state.items() if state == "excluded"}
    return directories, files, reintroduced


def _filelist_leftovers(root: Path = ROOT) -> "object":
    """Replay MANIFEST.in through FileList in memory; return re-included entries.

    ``allfiles`` contains every real private path under ``root`` plus synthetic
    multi-extension samples, so wildcard rules cannot hide a re-inclusion.
    Returns ``None`` when neither distutils nor setuptools provides FileList.
    """
    filelist_class = None
    for module_name in (
        "distutils.filelist", "setuptools.filelist", "setuptools._distutils.filelist",
    ):
        try:
            module = __import__(module_name, fromlist=["FileList"])
            filelist_class = module.FileList
            break
        except (ImportError, AttributeError):
            continue
    if filelist_class is None:
        return None

    private_prefixes = tuple(name + "/" for name in MANIFEST_EXCLUDED_DIRECTORIES) + tuple(
        sorted(FORBIDDEN_NAMES)
    )
    allfiles = set(_private_candidates(root))
    allfiles.update({"README.md", "pyproject.toml"})
    filelist = filelist_class()
    filelist.allfiles = sorted(allfiles)
    filelist.files = []
    sink = io.StringIO()
    with contextlib.redirect_stderr(sink):
        for line in _manifest_lines(root):
            try:
                filelist.process_template_line(line)
            except Exception:  # unknown or malformed line: the state replay still covers it
                continue
    return sorted(name for name in filelist.files if name.startswith(private_prefixes))


def check_packaging_config(root: Path = ROOT) -> None:
    """Ensure the build config cannot sweep private state into an sdist."""
    pyproject = Path(root) / "pyproject.toml"
    if not pyproject.is_file():
        raise ValueError("缺少 pyproject.toml")
    text = pyproject.read_text(encoding="utf-8")
    if not re.search(r"(?m)^include-package-data\s*=\s*false\s*$", text):
        raise ValueError("pyproject.toml 必须设置 include-package-data = false")

    directories, files, reintroduced = _manifest_rules(root)
    left_over = _filelist_leftovers(root)
    problems = []
    for name in MANIFEST_EXCLUDED_DIRECTORIES:
        if not (Path(root) / name).exists():
            continue
        if name in reintroduced:
            problems.append(name + "/ (先排除后又被 graft/include 重新纳入)")
        elif name not in directories:
            problems.append(name + "/")
    for name in sorted(FORBIDDEN_NAMES):
        if (Path(root) / name).exists() and name not in files:
            problems.append(name)
    if left_over:
        problems.extend("%s (FileList 重放后仍会打入清单)" % name for name in left_over)
    if problems:
        raise ValueError("MANIFEST.in 未完整排除私有本机文件: " + ", ".join(sorted(set(problems))))


def _is_wheel(path: Path) -> bool:
    return path.suffix == ".whl"


def _is_sdist(path: Path) -> bool:
    name = path.name
    return name.endswith(".tar.gz") or name.endswith(".tgz")


def distribution_artifacts(root: Path = ROOT) -> "list":
    dist = Path(root) / "dist"
    if not dist.is_dir():
        return []
    return sorted(
        path for path in dist.iterdir() if path.is_file() and (_is_wheel(path) or _is_sdist(path))
    )


def _is_zip(path: Path) -> bool:
    return _is_wheel(path) or zipfile.is_zipfile(str(path))


def _archive_entries(path: Path) -> "list":
    """Return (member name, link target) for every entry, directories included."""
    entries = []
    if _is_zip(path):
        with zipfile.ZipFile(str(path)) as archive:
            for info in archive.infolist():
                entries.append((info.filename, None))
        return entries
    with tarfile.open(str(path), "r:*") as archive:
        for member in archive.getmembers():
            link = member.linkname if (member.issym() or member.islnk()) else None
            entries.append((member.name, link))
    return entries


def _stream_leak(handle) -> "object":
    """Return the first private path in a binary stream, scanning it in full."""
    carry = b""
    while True:
        chunk = handle.read(SCAN_CHUNK_BYTES)
        if not chunk:
            return None
        window = carry + chunk
        for pattern in PRIVATE_PATH_PATTERNS:
            found = pattern.search(window)
            if found is not None:
                return found.group(0).decode("utf-8", "replace")
        carry = window[-SCAN_OVERLAP_BYTES:]


def _content_leaks(path: Path) -> "list":
    leaks = []
    if _is_zip(path):
        with zipfile.ZipFile(str(path)) as archive:
            for info in archive.infolist():
                if info.is_dir():
                    continue
                with archive.open(info) as handle:
                    leak = _stream_leak(handle)
                if leak is not None:
                    leaks.append((info.filename, leak))
        return leaks
    with tarfile.open(str(path), "r:*") as archive:
        for member in archive.getmembers():
            if not member.isfile():
                continue
            handle = archive.extractfile(member)
            if handle is None:
                continue
            with handle:
                leak = _stream_leak(handle)
            if leak is not None:
                leaks.append((member.name, leak))
    return leaks


def _member_name_reason(name: str) -> "object":
    normalized = name.replace("\\", "/")
    if normalized.startswith("//"):
        return "UNC 绝对路径成员名: " + name
    if normalized.startswith("/"):
        return "绝对路径成员名: " + name
    if ABSOLUTE_MEMBER_PATTERN.match(normalized):
        return "Windows 盘符绝对路径成员名: " + name
    return None


def _forbidden_reason(name: str, kind: str) -> "object":
    reason = _member_name_reason(name)
    if reason is not None:
        return reason
    parts = [part for part in name.replace("\\", "/").split("/") if part not in ("", ".")]
    if not parts:
        return None
    folded = [part.casefold() for part in parts]
    basename = folded[-1]
    for part in folded:
        if part in FORBIDDEN_DIRECTORIES:
            return "私有或运行态目录: " + part
    if kind == "wheel" and "tests" in folded:
        return "wheel 不得包含 tests 目录"
    if basename in FORBIDDEN_NAMES:
        return "本机配置文件: " + basename
    if basename.endswith(FORBIDDEN_SUFFIXES):
        return "运行态数据库或锁文件: " + basename
    if "project-review-" in basename:
        return "历史审查稿: " + basename
    return None


def artifact_violations(path: Path) -> "list":
    """Return a deterministic list of private-data violations in one artifact."""
    kind = "wheel" if _is_wheel(path) else "sdist"
    violations = []
    entries = _archive_entries(path)
    names = [name for name, _link in entries]
    for name, link in entries:
        reason = _forbidden_reason(name, kind)
        if reason is not None:
            violations.append("%s (%s)" % (name, reason))
        if link is not None:
            link_reason = _member_name_reason(link)
            if link_reason is not None:
                violations.append("%s (符号链接目标 %s)" % (name, link_reason))
    for name, leak in _content_leaks(path):
        violations.append("%s (泄露本机路径: %s)" % (name, leak))
    if kind == "wheel":
        missing = sorted(REQUIRED_WHEEL_FILES.difference(names))
        if missing:
            violations.append("wheel 缺少运行时文件: " + ", ".join(missing))
    return violations


def assert_artifact_clean(path: Path) -> None:
    violations = artifact_violations(Path(path))
    if violations:
        raise ValueError(
            "%s 包含私有数据或缺少运行时文件: %s" % (Path(path).name, "; ".join(violations))
        )


def check_artifacts(root: Path = ROOT) -> int:
    artifacts = distribution_artifacts(root)
    if not artifacts:
        print("No dist artifacts found; skipping archive inspection.")
        return 0
    if not any(_is_wheel(path) for path in artifacts):
        raise ValueError("Expected at least one wheel in dist/")
    for path in artifacts:
        assert_artifact_clean(path)
    return len(artifacts)


def main() -> int:
    version = assert_version_consistency()
    check_packaging_config()
    inspected = check_artifacts()
    if inspected:
        print(
            "Version %s consistent; %d distribution artifact(s) inspected: "
            "no private data, required runtime files present." % (version, inspected)
        )
    else:
        print(
            "Version %s consistent; MANIFEST.in rules verified "
            "(no dist artifacts were inspected)." % version
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
