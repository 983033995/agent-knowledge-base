from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

import akb
import memory_sources
import distiller


SOURCES = {"codex", "qoder", "cursor", "workbuddy", "deepseek", "antigravity"}


def _row_metadata(row: dict[str, Any]) -> dict[str, Any]:
    metadata = row.get("metadata") if isinstance(row, dict) else None
    return metadata if isinstance(metadata, dict) else {}


def _same_resolved_path(value: Any, target: str) -> bool:
    text = str(value or "").strip()
    if not text:
        return False
    path = Path(text).expanduser()
    if not path.is_absolute():
        return False
    try:
        return str(path.resolve()) == target
    except OSError:
        return False


def _belongs_to_project(row: dict[str, Any], project_path: str) -> bool:
    metadata = _row_metadata(row)
    target = str(Path(project_path).expanduser().resolve())
    raw_path = str(metadata.get("project_path") or "").strip()
    raw_key = str(metadata.get("project_key") or "").strip()
    if _same_resolved_path(raw_path, target) or _same_resolved_path(raw_key, target):
        return True
    if raw_path or raw_key:
        return False
    project_name = str(metadata.get("project") or "").strip()
    return bool(project_name) and project_name == Path(target).name


def _filter_project_recall(rows: list[dict[str, Any]], project_path: str, clean_query: str) -> list[dict[str, Any]]:
    """Drop untagged notes. User-scope notes stay only when the query itself matched."""
    kept: list[dict[str, Any]] = []
    for row in rows:
        if _belongs_to_project(row, project_path):
            kept.append(row)
            continue
        scope = str(_row_metadata(row).get("scope") or "").strip().casefold()
        if clean_query and scope == "user":
            kept.append(row)
    return kept


def recall(cwd: str, query: str = "", *, allow_global: bool = False) -> str:
    clean_cwd = str(cwd or "").strip()
    clean_query = str(query or "").strip()
    dirs = [akb.knowledge_directory(), akb.patterns_directory()]
    if clean_cwd:
        if not Path(clean_cwd).is_absolute():
            return ""
        project_path = str(Path(clean_cwd).expanduser().resolve())
        rows = akb.search_notes(
            query=clean_query, project=project_path, limit=3, directories=dirs,
        )
        rows = _filter_project_recall(rows, project_path, clean_query)
        if not rows:
            return ""
        context = akb.build_context_from_results(rows, project=project_path, max_chars=2800)
        return "<akb-recalled-context>\n" + context + "\n</akb-recalled-context>"

    if not allow_global or not clean_query:
        return ""
    rows = akb.search_notes(query=clean_query, project="", limit=3, directories=dirs)
    if not rows:
        return ""
    context = akb.build_context_from_results(rows, project="", max_chars=2800)
    return "<akb-recalled-context>\n" + context + "\n</akb-recalled-context>"


def _source_snapshot(path: Path, source: str) -> tuple[int, ...]:
    stat = path.stat()
    parts = [stat.st_mtime_ns, stat.st_size]
    if source == "antigravity" and path.name == "transcript.jsonl":
        full = memory_sources._sibling_regular_file(path, "transcript_full.jsonl")
        if full is not None:
            full_stat = full.stat()
            parts.extend([full_stat.st_mtime_ns, full_stat.st_size])
    return tuple(parts)


def capture(source: str, event: dict[str, Any]) -> dict[str, Any]:
    if source not in SOURCES:
        raise ValueError("未知生命周期来源")
    raw_path = event.get("transcript_path")
    if not isinstance(raw_path, str) or not Path(raw_path).is_absolute():
        return {"captured": False, "reason": "missing_transcript"}
    original_path = Path(raw_path).expanduser()
    if original_path.is_symlink():
        return {"captured": False, "reason": "unsafe_transcript"}
    path = original_path.resolve()
    if not path.is_file():
        return {"captured": False, "reason": "transcript_unavailable"}
    cwd = str(event.get("cwd") or "").strip()
    if source == "antigravity" and not cwd:
        workspace = ""
    elif not cwd or not Path(cwd).is_absolute():
        return {"captured": False, "reason": "missing_workspace"}
    else:
        workspace = str(Path(cwd).expanduser().resolve())
    snapshot_before = _source_snapshot(path, source)
    descriptor = {
        "source": source, "kind": "session", "path": str(path),
        "format": memory_sources._format(path), "project_path": workspace or None,
    }
    rows = memory_sources.read_source(descriptor)
    if workspace and any(row.get("project_path") and str(Path(row["project_path"]).resolve()) != workspace for row in rows):
        return {"captured": False, "reason": "workspace_mismatch"}
    if _source_snapshot(path, source) != snapshot_before:
        return {"captured": False, "reason": "transcript_changed"}
    session_id = str(event.get("session_id") or event.get("conversation_id") or hashlib.sha256(str(path).encode()).hexdigest())
    identity = hashlib.sha256(json.dumps([source, session_id, workspace or "global"], ensure_ascii=False).encode()).hexdigest()
    store = distiller.queue_store(distiller.load_settings())
    namespace = 'lifecycle:' + str(akb.vault_path().resolve())
    with akb.note_lock(store.db_path.parent / ('cursor-' + identity)):
        with store.transaction() as transaction:
            cursor = transaction.get_document(namespace, identity) or {'messages': {}, 'mtime_ns': 0}
        if cursor.get('mtime_ns', 0) > snapshot_before[0]:
            return {'captured': False, 'reason': 'older_snapshot'}
        seen = dict(cursor['messages'])
        budget = int(akb.load_config().get('session_excerpt_chars', 18000))
        if not cursor.get('initialized'):
            size, cutoff = 0, len(rows)
            for index in range(len(rows) - 1, -1, -1):
                length = len(str(rows[index].get('content') or ''))
                if size and size + length > budget:
                    break
                size += length
                cutoff = index
            for row in rows[:cutoff]:
                text = str(row.get('content') or '').strip()
                seen[str(row['record_id'])] = hashlib.sha256(text.encode()).hexdigest()
            with store.transaction() as transaction:
                transaction.put_document(namespace, identity, {'messages': seen, 'mtime_ns': 0, 'initialized': True})
        fresh = []
        for row in rows:
            text = str(row.get('content') or '').strip()
            key = str(row['record_id'])
            content_hash = hashlib.sha256(text.encode()).hexdigest()
            if text and seen.get(key) != content_hash:
                fresh.append((key, content_hash, text))
        if not fresh:
            return {'captured': False, 'reason': 'no_new_dialogue'}
        budget = int(akb.load_config().get('session_excerpt_chars', 18000))
        batches, batch, size = [], [], 0
        for key, value, text in fresh:
            for offset in range(0, len(text), budget):
                part = text[offset:offset + budget]
                part_key = key if len(text) <= budget else f'{key}:capture-part:{offset // budget}'
                if seen.get(part_key) == value:
                    continue
                if batch and size + len(part) + 2 > budget:
                    batches.append(batch)
                    batch, size = [], 0
                batch.append((part_key, value, part))
                size += len(part) + 2
        if batch:
            batches.append(batch)
        paths = []
        for batch in batches:
            batch_hash = hashlib.sha256(json.dumps([(key, value) for key, value, _ in batch]).encode()).hexdigest()
            note = akb.create_session_intake(
                source=source, title=f'{source} 自动会话采集',
                content='\n\n'.join(text for _, _, text in batch),
                project=Path(workspace).name if workspace else '', session_id=session_id,
                filename=f'lifecycle-{source}-{identity[:20]}-{batch_hash[:20]}.md',
                extra_metadata={
                    'capture_kind': 'lifecycle', 'project_path': workspace, 'project_key': workspace,
                    'scope': 'project' if workspace else 'user', 'transcript_mtime_ns': snapshot_before[0],
                    'transcript_path': str(path),
                },
            )
            queued = akb.enqueue_distillation(note)
            if not queued.get('queued') and queued.get('reason') != 'already_distilled':
                return {'captured': True, 'queued': False, 'path': str(note)}
            paths.append(str(note))
            seen.update({key: value for key, value, _ in batch})
            with store.transaction() as transaction:
                transaction.put_document(namespace, identity, {'messages': seen, 'mtime_ns': snapshot_before[0], 'initialized': True})
        seen.update({key: value for key, value, _ in fresh})
        with store.transaction() as transaction:
            transaction.put_document(namespace, identity, {'messages': seen, 'mtime_ns': snapshot_before[0], 'initialized': True})
        return {'captured': bool(paths), 'queued': bool(paths), 'path': paths[-1] if paths else None, 'paths': paths}
