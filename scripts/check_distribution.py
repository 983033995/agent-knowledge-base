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
PRIVATE_PATH_PATTERNS = (
    re.compile(r"/Users/[A-Za-z0-9._-]+"),
    re.compile(r"/Volumes/[A-Za-z0-9._-]+"),
    re.compile(r"/home/[A-Za-z0-9._-]+"),
    re.compile(r"[A-Za-z]:\\\\+Users\\\\+[A-Za-z0-9._-]+"),
)

# Root-level private directories that MANIFEST.in must exclude when present.
MANIFEST_EXCLUDED_DIRECTORIES = (
    "vault",
    ".distiller",
    ".poly-swarm",
    ".codegraph",
    ".workbuddy",
)

TEXT_LIMIT_BYTES = 1024 * 1024


def _project_version(text: str) -> str:
    section = re.search(r"(?ms)^\[project\]\s*$(.*?)(?=^\[|\Z)", text)
    if section is None:
        raise ValueError("pyproject.toml 缺少 [project]")
    found = re.search(r'(?m)^version\s*=\s*["\']([^"\']+)["\']', section.group(1))
    if found is None:
        raise ValueError("pyproject.toml 缺少 [project].version")
    return found.group(1)


def _init_version(text: str) -> str:
    found = re.search(r'(?m)^__version__\s*=\s*["\']([^"\']+)["\']', text)
    if found is None:
        raise ValueError("根 __init__.py 缺少 __version__")
    return found.group(1)


def _schema_version(text: str) -> str:
    found = re.search(r'(?m)^PACKAGE_VERSION\s*=\s*["\']([^"\']+)["\']', text)
    if found is None:
        raise ValueError("scripts/akb_schema.py 缺少 PACKAGE_VERSION")
    return found.group(1)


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


def _manifest_rules(root: Path) -> "set":
    path = Path(root) / "MANIFEST.in"
    if not path.is_file():
        raise ValueError("缺少 MANIFEST.in")
    excluded = set()
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        tokens = line.split()
        command = tokens[0].casefold()
        if command in {"recursive-exclude", "prune"} and len(tokens) > 1:
            excluded.add(tokens[1].strip("'\"").rstrip("/"))
        elif command in {"exclude", "global-exclude"}:
            for token in tokens[1:]:
                excluded.add(token.strip("'\"").rstrip("/"))
    return excluded


def check_packaging_config(root: Path = ROOT) -> None:
    """Ensure the build config cannot sweep private state into an sdist."""
    pyproject = Path(root) / "pyproject.toml"
    if not pyproject.is_file():
        raise ValueError("缺少 pyproject.toml")
    text = pyproject.read_text(encoding="utf-8")
    if not re.search(r"(?m)^include-package-data\s*=\s*false\s*$", text):
        raise ValueError("pyproject.toml 必须设置 include-package-data = false")

    excluded = _manifest_rules(root)
    missing = []
    for name in MANIFEST_EXCLUDED_DIRECTORIES:
        if (Path(root) / name).exists() and name not in excluded:
            missing.append(name + "/")
    for name in sorted(FORBIDDEN_NAMES):
        if (Path(root) / name).exists() and name not in excluded:
            missing.append(name)
    if missing:
        raise ValueError("MANIFEST.in 未排除私有本机文件: " + ", ".join(sorted(missing)))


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


def _archive_members(path: Path) -> "list":
    """Return (member name, decoded text or None) pairs for a wheel or sdist."""
    members = []
    if _is_wheel(path) or zipfile.is_zipfile(str(path)):
        with zipfile.ZipFile(str(path)) as archive:
            for info in archive.infolist():
                if info.is_dir():
                    continue
                text = None
                if info.file_size <= TEXT_LIMIT_BYTES:
                    try:
                        text = archive.read(info.filename).decode("utf-8")
                    except (UnicodeDecodeError, RuntimeError, zipfile.BadZipFile):
                        text = None
                members.append((info.filename, text))
        return members
    with tarfile.open(str(path), "r:*") as archive:
        for member in archive.getmembers():
            if not member.isfile():
                continue
            text = None
            if member.size <= TEXT_LIMIT_BYTES:
                handle = archive.extractfile(member)
                if handle is not None:
                    try:
                        text = handle.read().decode("utf-8")
                    except UnicodeDecodeError:
                        text = None
            members.append((member.name, text))
    return members


def _forbidden_reason(name: str, kind: str) -> "object":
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
    names = set()
    for name, text in _archive_members(path):
        names.add(name)
        reason = _forbidden_reason(name, kind)
        if reason is not None:
            violations.append("%s (%s)" % (name, reason))
        if text is not None:
            for pattern in PRIVATE_PATH_PATTERNS:
                matched = pattern.search(text)
                if matched is not None:
                    violations.append("%s (泄露本机路径: %s)" % (name, matched.group(0)))
                    break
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
        print("Version %s consistent; packaging config excludes private state." % version)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
