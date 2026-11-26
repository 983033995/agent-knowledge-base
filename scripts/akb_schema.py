"""Shared frontmatter contracts, without dependencies on runtime modules."""
from __future__ import annotations

from typing import Any, Mapping

PACKAGE_VERSION = "0.8.0"
SOURCES = ("codex", "qoder", "cursor", "workbuddy", "deepseek", "antigravity")
TEST_FIXTURE_TYPES = ("test-fixture", "test_fixture")
VALIDATION_FIXTURE_TYPES = ("validation", *TEST_FIXTURE_TYPES)
CANONICAL_FIXTURE_TYPES = frozenset({"validation", "test-fixture"})
INACTIVE_STATUSES = frozenset({
    "inactive", "superseded", "retracted", "archived", "pending", "deleted",
    "revoked", "conflict", "ignored",
})
INPUT_CONTEXT_FIELDS = (
    "project",
    "project_path",
    "project_key",
    "scope",
    "history_batch_id",
    "history_source_path",
    "history_project_path",
    "history_chunk",
    "history_chunks",
)


def normalize_type_token(value: Any) -> str:
    if value is None or isinstance(value, bool):
        return ""
    token = str(value).strip()
    for _ in range(3):
        stripped = token.strip("\"'").strip()
        if stripped == token:
            break
        token = stripped
    return token.casefold().replace("_", "-")


def memory_type_lineage_matches(
    source_meta: Mapping[str, Any], output_meta: Mapping[str, Any],
) -> bool:
    """Allow legacy omissions except when the source is a fixture."""
    source_type = normalize_type_token(source_meta.get("memory_type"))
    output_type = normalize_type_token(output_meta.get("memory_type"))
    if source_type and output_type:
        return source_type == output_type
    return bool(output_type) or source_type not in CANONICAL_FIXTURE_TYPES
