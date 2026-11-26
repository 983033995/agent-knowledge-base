"""Verify version consistency and reject private data in distributions."""
from __future__ import annotations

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


def _manifest_rules(root: Path) -> "tuple":
    """Return (directories excluded, files excluded, directories re-included).

    MANIFEST.in commands apply in file order, so a later ``graft`` or
    ``include <dir>/...`` undoes an earlier ``prune`` or
    ``recursive-exclude <dir> *``. ``exclude vault`` only removes the entry
    named ``vault`` and never counts as covering ``vault/note.md``.
    """
    path = Path(root) / "MANIFEST.in"
    if not path.is_file():
        raise ValueError("缺少 MANIFEST.in")
    excluded_dirs = set()
    included_dirs = set()
    excluded_files = set()
    included_files = set()

    def _reinclude_dir(name: str) -> None:
        excluded_dirs.discard(name)
        included_dirs.add(name)

    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        tokens = [token.strip("'\"") for token in line.split()]
        command = tokens[0].casefold()
        arguments = tokens[1:]
        if command == "prune" and arguments:
            name = arguments[0].rstrip("/")
            excluded_dirs.add(name)
            included_dirs.discard(name)
        elif command.endswith("-exclude") and len(arguments) > 1:
            name = arguments[0].rstrip("/")
            patterns = arguments[1:]
            if "*" in patterns:
                excluded_dirs.add(name)
                included_dirs.discard(name)
        elif command.endswith("-include") and len(arguments) > 1 and "*" in arguments[1:]:
            _reinclude_dir(arguments[0].rstrip("/"))
        elif command == "graft" and arguments:
            _reinclude_dir(arguments[0].rstrip("/"))
        elif command == "exclude" or command == "global-exclude":
            excluded_files.update(argument.rstrip("/") for argument in arguments)
            included_files.difference_update(arguments)
        elif command == "include":
            for argument in arguments:
                target = argument.rstrip("/")
                if "/" in target:
                    _reinclude_dir(target.split("/", 1)[0])
                else:
                    included_files.add(target)
                    excluded_files.discard(target)

    directories = excluded_dirs.difference(included_dirs)
    reintroduced = excluded_dirs.intersection(included_dirs)
    files = excluded_files.difference(included_files)
    return directories, files, reintroduced


def check_packaging_config(root: Path = ROOT) -> None:
    """Ensure the build config cannot sweep private state into an sdist."""
    pyproject = Path(root) / "pyproject.toml"
    if not pyproject.is_file():
        raise ValueError("缺少 pyproject.toml")
    text = pyproject.read_text(encoding="utf-8")
    if not re.search(r"(?m)^include-package-data\s*=\s*false\s*$", text):
        raise ValueError("pyproject.toml 必须设置 include-package-data = false")

    directories, files, reintroduced = _manifest_rules(root)
    missing = []
    for name in MANIFEST_EXCLUDED_DIRECTORIES:
        if not (Path(root) / name).exists():
            continue
        if name in reintroduced:
            missing.append(name + "/ (先排除后又被 graft/include 重新纳入)")
        elif name not in directories:
            missing.append(name + "/")
    for name in sorted(FORBIDDEN_NAMES):
        if (Path(root) / name).exists() and name not in files:
            missing.append(name)
    if missing:
        raise ValueError("MANIFEST.in 未完整排除私有本机文件: " + ", ".join(sorted(missing)))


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
