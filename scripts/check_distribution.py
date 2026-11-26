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
# The Windows form needs a common drive letter plus a nested component, so
# source escapes such as "s:\s*$" or "r:\nCorrection\" are not flagged.
PRIVATE_PATH_PATTERNS = (
    re.compile(rb"/Users/[A-Za-z0-9._-]+"),
    re.compile(rb"/Volumes/[A-Za-z0-9._-]+"),
    re.compile(rb"/home/[A-Za-z0-9._-]+"),
    re.compile(rb"[C-G]:\\+[A-Za-z0-9._-]{2,}\\+"),
    re.compile(
        rb"[A-Za-z]:\\+(?i:users|windows|program files|appdata|documents|desktop|temp)\\+"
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
    """Return (directories fully excluded, single files excluded).

    ``exclude vault`` removes only the entry named ``vault`` and leaves
    ``vault/note.md`` in the FileList, so a directory counts as excluded only
    with ``recursive-exclude <dir> *`` or ``prune <dir>``.
    """
    path = Path(root) / "MANIFEST.in"
    if not path.is_file():
        raise ValueError("缺少 MANIFEST.in")
    directories = set()
    files = set()
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        tokens = line.split()
        command = tokens[0].casefold()
        if command == "prune" and len(tokens) > 1:
            directories.add(tokens[1].strip("'\"").rstrip("/"))
        elif command == "recursive-exclude" and len(tokens) > 2:
            name = tokens[1].strip("'\"").rstrip("/")
            patterns = [token.strip("'\"") for token in tokens[2:]]
            if "*" in patterns:
                directories.add(name)
        elif command in {"exclude", "global-exclude"}:
            for token in tokens[1:]:
                files.add(token.strip("'\"").rstrip("/"))
    return directories, files


def check_packaging_config(root: Path = ROOT) -> None:
    """Ensure the build config cannot sweep private state into an sdist."""
    pyproject = Path(root) / "pyproject.toml"
    if not pyproject.is_file():
        raise ValueError("缺少 pyproject.toml")
    text = pyproject.read_text(encoding="utf-8")
    if not re.search(r"(?m)^include-package-data\s*=\s*false\s*$", text):
        raise ValueError("pyproject.toml 必须设置 include-package-data = false")

    directories, files = _manifest_rules(root)
    missing = []
    for name in MANIFEST_EXCLUDED_DIRECTORIES:
        if (Path(root) / name).exists() and name not in directories:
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


def _archive_names(path: Path) -> "list":
    names = []
    if _is_zip(path):
        with zipfile.ZipFile(str(path)) as archive:
            for info in archive.infolist():
                if not info.is_dir():
                    names.append(info.filename)
        return names
    with tarfile.open(str(path), "r:*") as archive:
        for member in archive.getmembers():
            if member.isfile():
                names.append(member.name)
    return names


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
    names = _archive_names(path)
    for name in names:
        reason = _forbidden_reason(name, kind)
        if reason is not None:
            violations.append("%s (%s)" % (name, reason))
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
