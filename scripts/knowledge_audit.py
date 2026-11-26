#!/usr/bin/env python3
"""Read-only aggregate quality audit for the active Markdown knowledge vault."""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import re
import sqlite3
import sys
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

import akb
import memory_sync


INACTIVE_STATUSES = {"superseded", "revoked", "conflict", "ignored", "pending"}
# Statuses that are out of service for the new read-only metrics. This is wider
# than INACTIVE_STATUSES so archived/deleted notes are not reported as actionable,
# without changing the historical inactive counters above.
STOPPED_STATUSES = INACTIVE_STATUSES | {"inactive", "retracted", "archived", "deleted"}
TEST_FIXTURE_TYPES = {"test-fixture", "test_fixture"}
FIXTURE_TYPES = {"validation", *TEST_FIXTURE_TYPES}
EXPIRED_SAMPLE_LIMIT = 20
CONSOLIDATION_GROUP_LIMIT = 25
_DATE_ONLY = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_ISO_FRACTION = re.compile(r"[.,](\d+)(?=[+-]|Z$|$)", re.IGNORECASE)
_ISO_SHORT_OFFSET = re.compile(r"([+-]\d{2})(\d{2})?$")
_WINDOWS_DRIVE = re.compile(r"^[A-Za-z]:[/\\]")
_UNC_PATH = re.compile(r"^[/\\]{2}")
# Embedded-path probes run on free text that carries a nested absolute path.
_EMBEDDED_FILE_URI = re.compile(r"file://[^\s'\"<>|\\)]+", re.IGNORECASE)
_EMBEDDED_UNC_PATH = re.compile(r"\\\\[^\s'\"<>|]+")
_EMBEDDED_WINDOWS_PATH = re.compile(r"(?<![\w])[A-Za-z]:[\\/](?:[^\s\\/'\"<>|]+[\\/])*[^\s\\/'\"<>|]*")
# Accept a leading ":" or "=" before a rooted path without treating "://" as one.
_EMBEDDED_POSIX_PATH = re.compile(
    r"(?:(?<![\w/%~+.\-=])|(?<=[:=]))(/(?:[^\s/\\'\"<>|]+/)*[^\s/\\'\"<>|]+)"
)
_QUOTED_SPAN = re.compile(r"(['\"])(.*?)\1")
# Private roots anywhere in a token force whole-token digests so paths with
# spaces or surrounding prose never leak a partially masked remainder.
_PRIVATE_ROOT = re.compile(
    r"(?:(?<![\w/%~+.\-=])|(?<=[:=]))/+(?:Users|Volumes|home)/|[A-Za-z]:[\\/]|\\\\|file://",
    re.IGNORECASE,
)
_CONSOLIDATION_PRIORITY = {
    "project-topic": 0,
    "project-title": 1,
    "topic": 2,
    "title": 3,
}
CONTEXT_FIELDS = ("project", "project_path", "project_key", "scope")
EMPTY_FIELD = re.compile(
    r"(?im)^\s*(?:#{1,6}\s*|[-*]\s*)?(适用条件|验证方式)\s*[：:]?\s*$"
)


def _canonical_memory_type(value: Any) -> str:
    return akb.search_index.normalize_type_token(value)


def _source_lineage(
    output_path: Path,
    output_metadata: dict[str, Any],
    vault: Path,
    source_cache: dict[Path, tuple[dict[str, Any], str] | str],
) -> tuple[str, bool, bool]:
    """Return (lineage label, reference present, reference readable)."""
    reference = str(output_metadata.get("source_session") or "").strip()
    if not reference:
        # This matches the existing search contract: no source reference is not
        # a reason by itself to hide a legacy note.
        return "legacy_no_source_reference", False, False

    raw_source = Path(reference).expanduser()
    if not raw_source.is_absolute():
        raw_source = vault / raw_source
    source_path = akb._safe_vault_path(raw_source)
    if source_path is None:
        return "source_outside_vault", True, False
    if source_path not in source_cache:
        if not source_path.is_file():
            source_cache[source_path] = "missing_source"
        else:
            try:
                before = source_path.stat()
                source_metadata, source_body = akb.read_note(source_path)
                after = source_path.stat()
            except (OSError, ValueError, UnicodeError):
                source_cache[source_path] = "source_unreadable"
            else:
                if (before.st_mtime_ns, before.st_size) != (after.st_mtime_ns, after.st_size):
                    source_cache[source_path] = "source_changed_during_audit"
                else:
                    body_hash = hashlib.sha256(source_body.strip().encode("utf-8")).hexdigest()
                    source_cache[source_path] = (source_metadata, body_hash)

    cached = source_cache[source_path]
    if isinstance(cached, str):
        return cached, True, False
    source_metadata, source_body_hash = cached
    if source_metadata.get("distillation_publication"):
        return "publication_pending", True, True

    published_paths = source_metadata.get("distilled_paths")
    if not isinstance(published_paths, list):
        return "source_pointer_missing", True, True
    resolved_paths: set[Path | None] = set()
    for value in published_paths:
        raw_value = str(value or "").strip()
        if not raw_value:
            continue
        candidate = Path(raw_value).expanduser()
        if not candidate.is_absolute():
            candidate = vault / candidate
        resolved_paths.add(akb._safe_vault_path(candidate))
    if output_path.resolve() not in resolved_paths:
        return "output_not_published", True, True

    expected_hash = str(output_metadata.get("source_input_hash") or "")
    if not expected_hash:
        return "legacy_missing_input_hash", True, True
    if expected_hash != source_body_hash or source_metadata.get("distilled_input_hash") != expected_hash:
        return "stale_source_content", True, True
    if any(str(output_metadata.get(key) or "") != str(source_metadata.get(key) or "") for key in CONTEXT_FIELDS):
        return "stale_source_scope", True, True
    if not akb.search_index.memory_type_lineage_matches(
        output_metadata.get("memory_type"),
        source_metadata.get("memory_type"),
    ):
        return "stale_source_memory_type", True, True
    return "current", True, True


def _normalize_iso_datetime(text: str) -> str:
    """Make one-digit fractions and ``+HHMM`` offsets parseable on Python 3.9."""
    if "T" not in text and " " in text:
        text = text.replace(" ", "T", 1)
    if len(text) <= 10:
        return text
    body, suffix = text[:10], text[10:]
    suffix = _ISO_SHORT_OFFSET.sub(
        lambda part: part.group(1) + ":" + (part.group(2) or "00"),
        suffix,
    )
    suffix = _ISO_FRACTION.sub(lambda part: "." + part.group(1)[:6].ljust(6, "0"), suffix)
    if suffix.endswith(("Z", "z")):
        suffix = suffix[:-1] + "+00:00"
    return body + suffix


def _valid_to_is_expired_local(value: Any, now: dt.datetime) -> bool:
    if isinstance(value, bool) or value is None or not isinstance(value, str):
        return False
    text = value.strip()
    if not text or text.lower() in {"null", "none", "false"}:
        return False
    try:
        if _DATE_ONLY.fullmatch(text):
            return now.date() > dt.date.fromisoformat(text)
        parsed = dt.datetime.fromisoformat(_normalize_iso_datetime(text))
        current = now if parsed.tzinfo is not None else now.replace(tzinfo=None)
        return current > parsed
    except (ValueError, OverflowError, OSError):
        return False


def _expiry_now() -> dt.datetime:
    """Local clock used by recall for date-only ``valid_to`` boundaries."""
    return dt.datetime.now().astimezone()


def valid_to_is_expired(value: Any, now: dt.datetime) -> bool:
    """Return whether ``valid_to`` is strictly past.

    Date-only values stay valid through the end of ``now``'s calendar day, so
    callers pass the same local ``datetime.now().astimezone()`` clock recall
    uses. Datetimes compare as instants. When the recall index exposes
    ``note_is_expired``, that implementation is authoritative; otherwise the
    local parser accepts Python 3.9 forms such as ``.1Z`` and ``+0800`` and
    swallows overflow.
    """
    checker = getattr(getattr(akb, "search_index", None), "note_is_expired", None)
    if callable(checker):
        try:
            return bool(checker(value, now))
        except (ValueError, OverflowError, OSError, TypeError):
            return False
    return _valid_to_is_expired_local(value, now)


def _path_digest(text: str) -> str:
    return "path:" + hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()[:16]


def _is_absolute_path_token(text: str) -> bool:
    stripped = text.strip()
    if not stripped:
        return False
    if _WINDOWS_DRIVE.match(stripped) or _UNC_PATH.match(stripped):
        return True
    return stripped.startswith("/") or stripped.startswith("\\")


def _looks_like_path(text: str) -> bool:
    stripped = text.strip()
    if not stripped:
        return False
    if _is_absolute_path_token(stripped) or stripped.lower().startswith("file:"):
        return True
    return any(
        pattern.search(stripped)
        for pattern in (_EMBEDDED_FILE_URI, _EMBEDDED_WINDOWS_PATH, _EMBEDDED_POSIX_PATH)
    )


def _redact_quoted_paths(text: str) -> str:
    """Digest a whole quoted span (spaces included) when it carries a path."""
    def _replace(match: "re.Match") -> str:
        quote, inner = match.group(1), match.group(2)
        if _looks_like_path(inner):
            return quote + _path_digest(inner) + quote
        return match.group(0)

    return _QUOTED_SPAN.sub(_replace, text)


def _redact_embedded_paths(text: str) -> str:
    """Replace absolute paths embedded in free text with ``path:<digest>`` tokens."""
    if _PRIVATE_ROOT.search(text):
        return _path_digest(text)
    redacted = _redact_quoted_paths(text)
    for pattern in (
        _EMBEDDED_FILE_URI, _EMBEDDED_UNC_PATH, _EMBEDDED_WINDOWS_PATH, _EMBEDDED_POSIX_PATH,
    ):
        redacted = pattern.sub(lambda match: _path_digest(match.group(0)), redacted)
    return redacted


def _redact_path_token(value: str) -> str:
    """Digest a whole absolute path, or redact absolute paths embedded in a token."""
    if _is_absolute_path_token(value):
        return _path_digest(value)
    return _redact_embedded_paths(value)


def _project_is_path(text: str) -> bool:
    if _is_absolute_path_token(text):
        return True
    return "/" in text or "\\" in text


def _public_project(value: str) -> str:
    if not value:
        return ""
    if _project_is_path(value):
        return _path_digest(value)
    return _redact_embedded_paths(value)


def _valid_to_text(value: Any) -> str:
    if isinstance(value, bool) or value is None:
        return ""
    text = str(value).strip()[:64]
    redacted = _redact_embedded_paths(text)
    if redacted != text:
        return redacted
    if _is_absolute_path_token(text) or _project_is_path(text):
        return _path_digest(text)
    return text


def normalize_consolidation_label(value: Any) -> str:
    """Casefold, flatten punctuation, and collapse whitespace."""
    if isinstance(value, bool) or value is None:
        return ""
    text = str(value).strip().casefold().replace("_", " ")
    text = re.sub(r"[^\w\s]+", " ", text, flags=re.UNICODE)
    return re.sub(r"\s+", " ", text).strip()


def consolidation_fingerprint(match: str, normalized_key: str) -> str:
    payload = match + "\n" + normalized_key
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def _project_key(value: Any) -> str:
    if isinstance(value, bool) or value is None:
        return ""
    return str(value).strip().casefold()


def _label_values(value: Any) -> list[str]:
    if isinstance(value, bool) or value is None:
        return []
    if isinstance(value, str):
        return [value]
    if isinstance(value, (list, tuple)):
        values = []
        for item in value:
            if isinstance(item, (bool, dict, list, tuple)) or item is None:
                continue
            values.append(str(item))
        return values
    return []


def _topic_labels(metadata: dict[str, Any]) -> list[str]:
    raw_values: list[str] = []
    for key in ("topic", "subject", "theme", "topics"):
        raw_values.extend(_label_values(metadata.get(key)))
    labels: list[str] = []
    for value in raw_values:
        label = normalize_consolidation_label(value)
        if label and label not in labels:
            labels.append(label)
    labels.sort()
    return labels


def _source_token(value: str, vault: Path) -> str:
    raw = value.strip()
    if raw.lower().startswith("file:"):
        return _path_digest(raw)
    if _WINDOWS_DRIVE.match(raw) or _UNC_PATH.match(raw):
        return _path_digest(raw)
    text = raw.replace("\\", "/")
    path = Path(text).expanduser()
    if path.is_absolute() or text.startswith("/"):
        try:
            relative = path.resolve().relative_to(vault.resolve())
        except (OSError, RuntimeError, ValueError, OverflowError):
            return _path_digest(raw)
        return relative.as_posix().casefold()
    redacted = _redact_embedded_paths(raw)
    if redacted != raw:
        return redacted.casefold()
    return text.casefold()


def _provenance(metadata: dict[str, Any], relative: str, vault: Path) -> str:
    session = metadata.get("source_session")
    if isinstance(session, str) and session.strip():
        return "session:" + _source_token(session, vault)
    for key, prefix in (
        ("source", "source"),
        ("origin", "origin"),
        ("extracted_by", "extracted"),
        ("managed_by", "managed"),
    ):
        raw = metadata.get(key)
        if isinstance(raw, str) and raw.strip():
            return prefix + ":" + _source_token(raw, vault)
    return "file:" + relative.casefold()


def _consolidation_signatures(record: dict[str, Any]) -> list[tuple[str, str]]:
    signatures: list[tuple[str, str]] = []
    title = str(record.get("title") or "")
    project = str(record.get("project") or "")
    topics = record.get("topics") if isinstance(record.get("topics"), list) else []
    if project and title:
        signatures.append(("project-title", project + "\n" + title))
    for topic in topics:
        topic_text = str(topic or "")
        if not topic_text:
            continue
        if project:
            signatures.append(("project-topic", project + "\n" + topic_text))
        signatures.append(("topic", topic_text))
    if title:
        signatures.append(("title", title))
    return signatures


def cross_source_groups(records: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], int]:
    """Group active notes that share a project/topic/title across sources.

    Raw titles are omitted. Groups need at least two files and two provenance
    values, are deterministically ordered, and are truncated to the top 25.
    """
    buckets: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for record in records:
        for match, key in _consolidation_signatures(record):
            buckets[(match, key)].append(record)

    grouped: list[dict[str, Any]] = []
    for (match, key), members in buckets.items():
        files = sorted({str(item.get("relative") or "") for item in members if item.get("relative")})
        sources = sorted({str(item.get("provenance") or "") for item in members if item.get("provenance")})
        if len(files) < 2 or len(sources) < 2:
            continue
        project_values = {str(item.get("project") or "") for item in members}
        shared_project = next(iter(project_values)) if len(project_values) == 1 else ""
        safe_members = [_redact_path_token(item) for item in files]
        safe_sources = [_redact_path_token(item) for item in sources]
        grouped.append({
            "match": match,
            "key_fingerprint": consolidation_fingerprint(match, key),
            "members": safe_members,
            "sources": safe_sources,
            "file_count": len(files),
            "source_count": len(sources),
            "project": _public_project(shared_project),
        })

    best: dict[tuple[str, ...], dict[str, Any]] = {}
    for group in grouped:
        member_key = tuple(group["members"])
        previous = best.get(member_key)
        if previous is None:
            best[member_key] = group
            continue
        rank = _CONSOLIDATION_PRIORITY.get(str(group["match"]), 9)
        previous_rank = _CONSOLIDATION_PRIORITY.get(str(previous["match"]), 9)
        if rank < previous_rank or (
            rank == previous_rank and group["key_fingerprint"] < previous["key_fingerprint"]
        ):
            best[member_key] = group

    ordered = sorted(
        best.values(),
        key=lambda group: (
            -int(group["source_count"]),
            -int(group["file_count"]),
            _CONSOLIDATION_PRIORITY.get(str(group["match"]), 9),
            str(group["key_fingerprint"]),
            tuple(group["members"]),
        ),
    )
    return ordered[:CONSOLIDATION_GROUP_LIMIT], len(ordered)


def _note_kind(relative: str, metadata: dict[str, Any], knowledge_prefix: str, patterns_prefix: str, decisions_prefix: str) -> str:
    if patterns_prefix and (relative == patterns_prefix.rstrip("/") or relative.startswith(patterns_prefix)):
        return "pattern"
    note_type = _canonical_memory_type(metadata.get("type"))
    if note_type in {"decision", "decision-record"} and decisions_prefix and (relative == decisions_prefix.rstrip("/") or relative.startswith(decisions_prefix)):
        return "decision"
    if knowledge_prefix and (relative == knowledge_prefix.rstrip("/") or relative.startswith(knowledge_prefix)):
        return "knowledge"
    return "other"


def audit_report() -> dict[str, Any]:
    """Scan current search-scope Markdown once; never create or alter local state."""
    observed = dt.datetime.now(dt.timezone.utc)
    expiry_now = _expiry_now()
    try:
        vault = akb.vault_path()
        if not vault.is_dir():
            return {
                "status": "error",
                "observed_at": observed.isoformat(timespec="seconds"),
                "error_code": "vault_unavailable",
                "read_only": True,
                "cloud_requests": 0,
            }
        config = akb.load_config()
        knowledge_prefix = akb.configured_directory_from(config, "knowledge_directory").rstrip("/") + "/"
        patterns_prefix = akb.configured_directory_from(config, "patterns_directory").rstrip("/") + "/"
        decisions_prefix = akb.configured_directory_from(config, "decisions_directory").rstrip("/") + "/"
        notes = list(akb.iter_notes(readonly=True))
    except (OSError, ValueError, UnicodeError, RuntimeError, TypeError):
        return {
            "status": "error",
            "observed_at": observed.isoformat(timespec="seconds"),
            "error_code": "knowledge_audit_setup_failed",
            "read_only": True,
            "cloud_requests": 0,
        }

    source_cache: dict[Path, tuple[dict[str, Any], str] | str] = {}
    published_notes: set[str] | None = None
    expired_records: list[dict[str, str]] = []
    consolidation_records: list[dict[str, Any]] = []
    try:
        resolved_vault = vault.resolve()
    except (OSError, RuntimeError):
        resolved_vault = vault

    status_counts: Counter[str] = Counter()
    type_counts: Counter[str] = Counter()
    model_counts: Counter[str] = Counter()
    scope_counts: Counter[str] = Counter()
    evidence_counts: Counter[str] = Counter()
    lineage_counts: Counter[str] = Counter()
    empty_maintenance_fields: Counter[str] = Counter()
    title_groups: dict[str, list[tuple[str, str, str, bool]]] = defaultdict(list)
    counts: Counter[str] = Counter()
    errors: Counter[str] = Counter()
    uncertain_sync_visibility = False
    unreadable_notes = 0

    try:
        for path in notes:
            try:
                metadata, body = akb.read_note(path)
            except (OSError, ValueError, UnicodeError):
                unreadable_notes += 1
                continue
            relative = path.relative_to(vault).as_posix()
            status = _redact_path_token(str(metadata.get("status") or "active"))
            note_type = _redact_path_token(str(metadata.get("type") or "<missing>"))
            norm_note_type = _canonical_memory_type(metadata.get("type"))
            norm_memory_type = _canonical_memory_type(metadata.get("memory_type"))
            model = _redact_path_token(
                str(metadata.get("model") or metadata.get("distiller_model") or "<missing>")
            )
            scope = _redact_path_token(str(metadata.get("scope") or "<missing>"))
            evidence = _redact_path_token(str(metadata.get("evidence_level") or "<missing>"))
            generated = metadata.get("source") == "gemini-distiller" or metadata.get("managed_by") == "akb-distiller"
            inactive = status in INACTIVE_STATUSES
            fixture = (
                norm_note_type in akb.search_index.CANONICAL_FIXTURE_TYPES
                or norm_memory_type in akb.search_index.CANONICAL_FIXTURE_TYPES
            )
            session_evidence = norm_note_type == "session-evidence"
            sync_managed = metadata.get("managed_by") == "akb-sync"

            counts["notes_scanned"] += 1
            status_counts[status] += 1
            type_counts[note_type] += 1
            if generated:
                counts["generated"] += 1
                model_counts[model] += 1
                scope_counts[scope] += 1
                evidence_counts[evidence] += 1
                if not metadata.get("source_input_hash") or not metadata.get("source_context_hash"):
                    counts["legacy_generated"] += 1
                if inactive:
                    counts["inactive_generated"] += 1
                lineage, source_present, source_readable = _source_lineage(path, metadata, vault, source_cache)
                lineage_counts[lineage] += 1
                if source_present:
                    counts["generated_with_source_reference"] += 1
                if source_readable:
                    counts["generated_with_readable_source"] += 1
                if inactive:
                    counts["generated_visible_by_lineage"] += 0
                elif lineage in {"current", "legacy_no_source_reference"}:
                    counts["generated_visible_by_lineage"] += 1

                for field in EMPTY_FIELD.findall(body):
                    empty_maintenance_fields[field] += 1

            if sync_managed:
                if published_notes is None and not uncertain_sync_visibility:
                    try:
                        published_notes = memory_sync.published_notes()
                    except (OSError, ValueError, sqlite3.Error):
                        uncertain_sync_visibility = True
                sync_published = published_notes is not None and relative in published_notes
                if not sync_published:
                    counts["sync_managed_not_visible"] += 1
            else:
                sync_published = True

            note_expired = (
                status not in STOPPED_STATUSES
                and valid_to_is_expired(metadata.get("valid_to"), expiry_now)
            )
            default_visible = (
                not inactive
                and not note_expired
                and not session_evidence
                and not fixture
                and sync_published
                and (not generated or lineage in {"current", "legacy_no_source_reference"})
            )
            if default_visible:
                counts["eligible_for_default_retrieval"] += 1
            if fixture:
                counts["validation_or_fixture_notes"] += 1
            if inactive:
                counts["inactive"] += 1
            if session_evidence:
                counts["session_evidence_excluded"] += 1

            if generated:
                counts["generated_default_visible"] += int(default_visible)
                counts["generated_default_excluded"] += int(not default_visible)

            kind = _note_kind(relative, metadata, knowledge_prefix, patterns_prefix, decisions_prefix)
            title = akb.note_title(path, metadata).casefold()
            body_hash = hashlib.sha256(body.strip().encode("utf-8")).hexdigest()
            title_groups[title].append((kind, status, body_hash, generated))
            if note_expired:
                expired_records.append({
                    "path": _redact_path_token(relative),
                    "valid_to": _valid_to_text(metadata.get("valid_to")),
                })
            elif status not in STOPPED_STATUSES:
                consolidation_records.append({
                    "relative": relative,
                    "title": normalize_consolidation_label(title),
                    "topics": _topic_labels(metadata),
                    "project": _project_key(metadata.get("project")),
                    "provenance": _provenance(metadata, relative, resolved_vault),
                })

        collision_counts: Counter[str] = Counter(
            {
                "duplicate_title_groups": 0,
                "knowledge_pattern_pair_groups": 0,
                "same_kind_collision_groups": 0,
                "multiple_active_groups": 0,
                "identical_body_groups": 0,
            }
        )
        for group in title_groups.values():
            if len(group) < 2:
                continue
            collision_counts["duplicate_title_groups"] += 1
            kinds = Counter(row[0] for row in group)
            if len(group) == 2 and kinds == Counter({"knowledge": 1, "pattern": 1}):
                collision_counts["knowledge_pattern_pair_groups"] += 1
            elif max(kinds.values()) > 1:
                collision_counts["same_kind_collision_groups"] += 1
            if sum(status == "active" for _, status, _, _ in group) > 1:
                collision_counts["multiple_active_groups"] += 1
            if len({body_hash for _, _, body_hash, _ in group}) < len(group):
                collision_counts["identical_body_groups"] += 1

        if unreadable_notes:
            errors["note_read_errors"] += unreadable_notes
        if uncertain_sync_visibility:
            errors["sync_visibility_unavailable"] += 1
        expired_records.sort(key=lambda item: (item["path"], item["valid_to"]))
        groups, group_count = cross_source_groups(consolidation_records)
        return {
            "status": "partial" if errors else "ok",
            "observed_at": observed.isoformat(timespec="seconds"),
            "read_only": True,
            "cloud_requests": 0,
            "notes_scanned": counts["notes_scanned"],
            "unreadable_notes": unreadable_notes,
            "effective": {
                "eligible_for_default_retrieval": counts["eligible_for_default_retrieval"],
                "generated_default_visible": counts["generated_default_visible"],
                "generated_default_excluded": counts["generated_default_excluded"],
                "generated_visible_by_lineage": counts["generated_visible_by_lineage"],
                "sync_managed_not_visible": counts["sync_managed_not_visible"],
                "validation_or_fixture_notes": counts["validation_or_fixture_notes"],
                "session_evidence_excluded": counts["session_evidence_excluded"],
                "inactive": counts["inactive"],
            },
            "generated": {
                "total": counts["generated"],
                "legacy_missing_fingerprints": counts["legacy_generated"],
                "inactive": counts["inactive_generated"],
                "with_source_reference": counts["generated_with_source_reference"],
                "with_readable_source": counts["generated_with_readable_source"],
                "lineage": dict(sorted(lineage_counts.items())),
                "models": dict(sorted(model_counts.items())),
                "scopes": dict(sorted(scope_counts.items())),
                "evidence_levels": dict(sorted(evidence_counts.items())),
            },
            "note_statuses": dict(sorted(status_counts.items())),
            "note_types": dict(sorted(type_counts.items())),
            "empty_maintenance_fields": dict(sorted(empty_maintenance_fields.items())),
            "title_collisions": dict(collision_counts),
            "expired_by_valid_to": {
                "count": len(expired_records),
                "sample": expired_records[:EXPIRED_SAMPLE_LIMIT],
            },
            "consolidation_candidates": {
                "group_count": group_count,
                "cross_source_groups": groups,
            },
            "issues": dict(sorted(errors.items())),
        }
    except (OSError, ValueError, UnicodeError, RuntimeError, TypeError, sqlite3.Error):
        return {
            "status": "error",
            "observed_at": observed.isoformat(timespec="seconds"),
            "error_code": "knowledge_audit_failed",
            "read_only": True,
            "cloud_requests": 0,
        }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="只读汇总 Agent 知识库来源与质量")
    parser.parse_args(argv)
    result = audit_report()
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result["status"] == "ok" else 1


if __name__ == "__main__":
    raise SystemExit(main())
