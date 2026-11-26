"""Reject private data and missing runtime files in a built wheel."""
from __future__ import annotations

from pathlib import Path
import re
import zipfile

ROOT = Path(__file__).resolve().parents[1]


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


def assert_root_version_matches() -> None:
    project_version = _project_version((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    package_version = _init_version((ROOT / "__init__.py").read_text(encoding="utf-8"))
    if project_version != package_version:
        raise ValueError(
            f"仓库根 pyproject 版本 {project_version} 与 __init__.__version__ {package_version} 不一致"
        )


def main() -> int:
    assert_root_version_matches()
    wheels = list((ROOT / "dist").glob("*.whl"))
    if len(wheels) != 1:
        raise ValueError("Expected one wheel in dist/")
    with zipfile.ZipFile(wheels[0]) as archive:
        names = set(archive.namelist())
        forbidden = {"vault", ".distiller", ".codegraph", ".workbuddy", "tests", "__pycache__"}
        for name in names:
            parts = Path(name).parts
            if forbidden.intersection(parts) or Path(name).name in {"config.json", "distiller.json"} or "PROJECT-REVIEW-" in name:
                raise ValueError("Distribution contains a private or runtime file: " + name)
        required = {"akb_runtime/scripts/akb.py", "akb_runtime/scripts/distiller.py",
                    "akb_runtime/scripts/search_index.py",
                    "akb_runtime/akb_launcher.py", "akb_runtime/config.example.json",
                    "akb_runtime/distiller.example.json"}
        if not required.issubset(names):
            raise ValueError("Distribution missing required runtime files")
    print("Wheel inspected: private data excluded; launchers and safe defaults present.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
