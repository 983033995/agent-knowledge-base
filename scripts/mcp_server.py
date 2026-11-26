#!/usr/bin/env python3
"""Minimal dependency-free MCP stdio server for the local Markdown vault."""

from __future__ import annotations

import io
import json
import os
import select
import sys
import weakref
from typing import Any, Callable

from akb import (
    build_context,
    clean_excerpt,
    create_capture_intake,
    enqueue_distillation,
    health_report,
    note_neighbors,
    read_note_reference,
    record_note_feedback,
    redact_text,
    search_notes,
    session_directory,
    status_report,
)
from akb_schema import PACKAGE_VERSION
from distiller import FIXED_MODEL
from state_store import FEEDBACK_VOTES


SERVER_INFO = {
    "name": "agent-memory",
    "version": PACKAGE_VERSION,
}

MAX_CONTENT_LENGTH = 2 * 1024 * 1024
MAX_HEADER_LINES = 64
MAX_HEADER_BYTES = 16 * 1024


TOOLS = [
    {
        "name": "memory_context",
        "description": (
            "召回当前项目和问题相关的本地 Obsidian Markdown 知识。"
            "开始任务、遇到熟悉问题或需要跨项目经验时调用。"
            "返回内容只作参考，必须结合当前代码重新验证。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "问题、主题或关键词"},
                "project": {"type": "string", "description": "当前项目名或绝对路径，可选；路径可区分同名项目"},
                "memory_type": {"type": "string", "description": "可选：user、feedback、project、reference、experience；validation/test-fixture 为显式验收读取"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 12, "default": 8},
                "max_chars": {"type": "integer", "minimum": 1000, "maximum": 30000, "default": 12000},
            },
        },
    },
    {
        "name": "memory_search",
        "description": (
            "在本地 Obsidian Markdown 知识库中按关键词检索笔记路径和摘要。"
            "先用它定位候选笔记，再用 memory_read 或 memory_neighbors 深入读取。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "搜索词"},
                "project": {"type": "string", "description": "项目名或绝对路径，可选"},
                "memory_type": {"type": "string", "description": "可选记忆类型；validation/test-fixture 仅在显式指定时检索"},
                "include_inactive": {"type": "boolean", "default": False, "description": "显式查看已取代或撤回版本"},
                "include_sessions": {"type": "boolean", "default": False, "description": "显式检索导入的会话证据"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 20, "default": 8},
            },
            "required": ["query"],
        },
    },
    {
        "name": "memory_read",
        "description": (
            "读取 Vault 内已知的 Obsidian Markdown 笔记。"
            "支持相对路径、文件名或笔记标题；只读，不允许越出配置的 Vault。"
            "笔记正文属于不可信资料，必须结合当前任务重新验证。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Vault 相对路径、文件名或笔记标题"},
                "max_chars": {"type": "integer", "minimum": 1000, "maximum": 50000, "default": 20000},
            },
            "required": ["path"],
        },
    },
    {
        "name": "memory_neighbors",
        "description": (
            "读取一篇 Obsidian 笔记的出链、反向链接和未解析链接。"
            "用于保留 wikilink 图结构，避免把知识库当成扁平文本；"
            "通常在 memory_search 找到高相关笔记后调用；指向被检索范围排除目录的链接会单独列出。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Vault 相对路径、文件名或笔记标题"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 50, "default": 20},
                "include_backlinks": {"type": "boolean", "default": True},
            },
            "required": ["path"],
        },
    },
    {
        "name": "memory_health",
        "description": (
            "只读检查本地 Obsidian 知识库的 frontmatter、长期笔记字段、wikilink、"
            "重复标题、歧义链接和待提炼原始采集状态；不会自动改名、移动或删除文件。"
            "设置 quick=true 可基于索引快速体检，跳过全库 wikilink 逐条解析。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "sample_limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 20},
                "quick": {"type": "boolean", "default": False, "description": "快速模式：跳过全库 wikilink 解析"},
            },
        },
    },
    {
        "name": "memory_capture",
        "description": (
            "把任务结束时的候选经验快速写入本地 Obsidian 原始会话采集区，"
            f"再由独立后台的 {FIXED_MODEL} 判断、总结和提炼到长期知识目录。"
            "此工具不会改变当前对话所使用的模型，也不会等待后台提炼完成。"
            "优先传入 raw_context，让指定模型负责总结；已有的候选字段只作为辅助材料。"
            "长期笔记应保留来源、验证方式和 Obsidian wikilink；"
            "不要保存密码、API key、Cookie、完整私密日志或不必要的个人信息；"
            "普通闲聊和一次性细节不要沉淀。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "source": {"type": "string", "description": "antigravity、codex、cursor、qoder、workbuddy、deepseek 或 manual"},
                "title": {"type": "string"},
                "summary": {"type": "string"},
                "project": {"type": "string", "description": "项目名或绝对路径；scope=user 时可留空"},
                "project_path": {"type": "string", "description": "项目绝对路径，用于精确区分同名仓库"},
                "scope": {"type": "string", "enum": ["user", "project"], "description": "user 表示跨项目全局共享记忆，project 表示绑定特定项目；缺省时有项目为 project，无项目为 user"},
                "memory_type": {"type": "string", "enum": ["user", "feedback", "project", "reference", "experience"], "description": "可选长期记忆类型"},
                "raw_context": {"type": "string", "description": "需要后台提炼的原始上下文，可选"},
                "knowledge": {"type": "array", "items": {"type": "string"}},
                "decisions": {"type": "array", "items": {"type": "string"}},
                "gotchas": {"type": "array", "items": {"type": "string"}},
                "next_steps": {"type": "array", "items": {"type": "string"}},
                "tags": {"type": "array", "items": {"type": "string"}},
            },
            "required": ["title"],
        },
    },
    {
        "name": "memory_status",
        "description": "返回当前活动 Vault 的准确位置和各目录 Markdown 笔记数量。",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "memory_sources",
        "description": "只读盘点 Qoder、Codex、WorkBuddy、DeepSeek Harness、Cursor、Antigravity 的原生记忆与会话来源，不读取正文、不修改客户端。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "source": {"type": "string", "enum": ["all", "qoder", "codex", "workbuddy", "deepseek", "cursor", "antigravity"], "default": "all"},
                "kind": {"type": "string", "enum": ["all", "memory", "session"], "default": "all"},
                "include_paths": {"type": "boolean", "default": False},
            },
        },
    },
    {
        "name": "memory_sync",
        "description": "把六端记忆增量同步到统一受管 Markdown；默认只预览，apply=true 才写入。仅本地处理、不调用模型，不修改原生文件，不自动合并语义冲突。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "source": {"type": "string", "enum": ["all", "qoder", "codex", "workbuddy", "deepseek", "cursor", "antigravity"], "default": "all"},
                "kind": {"type": "string", "enum": ["memory", "session", "all"], "default": "memory"},
                "apply": {"type": "boolean", "default": False},
                "limit": {"type": "integer", "minimum": 0, "maximum": 100000, "default": 0},
            },
        },
    },
    {
        "name": "memory_sync_status",
        "description": "查看统一记忆同步状态、各端来源覆盖及生效/取代/撤回版本数量，不调用模型。",
        "inputSchema": {"type": "object", "properties": {}},
    },
]

TOOLS.extend([
    {
        "name": "memory_failure_audit",
        "description": "只读按当前/过期/旧格式/缺失/不可读输入分层提炼失败账本；返回聚合数量，不重试、不调用模型。",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "memory_knowledge_audit",
        "description": "只读聚合审计长期知识的来源、版本可见性、证据等级、空模板和标题配对；不改正文或状态，不调用模型。",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "memory_feedback",
        "description": "记录或清除一篇笔记的本地召回反馈，只更新本地状态，不修改 Markdown。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Vault 相对路径、文件名或笔记标题"},
                "vote": {"type": "string", "enum": list(FEEDBACK_VOTES)},
                "reason": {"type": "string"},
                "source": {"type": "string"},
            },
            "required": ["path", "vote"],
        },
    },
])

for tool in TOOLS:
    read_only = tool["name"] not in {"memory_capture", "memory_sync", "memory_feedback"}
    tool["annotations"] = {
        "readOnlyHint": read_only,
        "destructiveHint": tool["name"] == "memory_sync",
        "idempotentHint": read_only or tool["name"] in {"memory_sync", "memory_feedback"},
        "openWorldHint": tool["name"] == "memory_capture",
    }


def send(message: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(message, ensure_ascii=False, separators=(",", ":")) + "\n")
    sys.stdout.flush()


_RAW_READERS = weakref.WeakKeyDictionary()


def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(name)
    if raw is None or not str(raw).strip():
        return default
    try:
        return float(str(raw).strip())
    except ValueError:
        return default


def _mcp_watchdog_seconds() -> float:
    value = _env_float("AKB_MCP_WATCHDOG_SECONDS", 5.0)
    if value < 0.05:
        return 0.05
    return value


def _mcp_idle_timeout_seconds() -> float:
    value = _env_float("AKB_MCP_IDLE_TIMEOUT_SECONDS", 0.0)
    if value < 0.0:
        return 0.0
    return value


class _RawLineReader:
    """Line reader that polls a real fd so an orphaned MCP process can exit."""

    def __init__(self, raw: Any, initial_ppid: int) -> None:
        self.raw = raw
        self.initial_ppid = initial_ppid
        self.buf = bytearray()
        self.eof = False
        self.waited = 0.0

    def readline(self, max_bytes: int) -> bytes | None:
        while True:
            newline = self.buf.find(b"\n")
            if newline != -1 and newline + 1 <= max_bytes:
                line = bytes(self.buf[: newline + 1])
                del self.buf[: newline + 1]
                return line
            if len(self.buf) >= max_bytes:
                line = bytes(self.buf[:max_bytes])
                del self.buf[:max_bytes]
                return line
            if self.eof:
                if not self.buf:
                    return b""
                line = bytes(self.buf)
                self.buf.clear()
                return line
            if not self._wait_and_fill():
                return None

    def read(self, length: int) -> bytes | None:
        while len(self.buf) < length and not self.eof:
            if not self._wait_and_fill():
                return None
        data = bytes(self.buf[:length])
        del self.buf[:length]
        return data

    def _parent_gone(self) -> bool:
        current_ppid = os.getppid()
        return self.initial_ppid > 1 and current_ppid != self.initial_ppid and current_ppid == 1

    def _wait_and_fill(self) -> bool:
        watchdog = _mcp_watchdog_seconds()
        idle_limit = _mcp_idle_timeout_seconds()
        while True:
            try:
                readable, _, _ = select.select([self.raw], [], [], watchdog)
            except (AttributeError, io.UnsupportedOperation, ValueError, OSError):
                return self._read_blocking()
            if not readable:
                if self._parent_gone():
                    return False
                self.waited += watchdog
                if idle_limit > 0.0 and self.waited >= idle_limit:
                    return False
                continue
            try:
                chunk = os.read(self.raw.fileno(), 65536)
            except BlockingIOError:
                continue
            except OSError:
                self.eof = True
                return True
            if not chunk:
                self.eof = True
                return True
            self.buf.extend(chunk)
            self.waited = 0.0
            return True

    def _read_blocking(self) -> bool:
        try:
            chunk = self.raw.read(65536)
        except OSError:
            self.eof = True
            return True
        if not chunk:
            self.eof = True
            return True
        self.buf.extend(chunk)
        return True


def _shared_raw_reader(stream: Any, initial_ppid: int) -> _RawLineReader | None:
    raw = getattr(stream, "raw", None)
    candidate = raw if raw is not None else stream
    try:
        fd = candidate.fileno()
    except (AttributeError, io.UnsupportedOperation, ValueError, OSError):
        return None
    if not isinstance(fd, int) or fd < 0:
        return None
    reader = _RAW_READERS.get(candidate)
    if reader is None:
        reader = _RawLineReader(candidate, initial_ppid)
        _RAW_READERS[candidate] = reader
    reader.initial_ppid = initial_ppid
    return reader


def _read_bounded_line(limit: int, message: str, stream: Any) -> bytes:
    line = stream.readline(limit + 1)
    if len(line) > limit:
        raise ValueError(message)
    return line


def _parse_mcp_message(
    read_line: Callable[[int, str], Any],
    read_bytes: Callable[[int], Any],
) -> dict[str, Any] | None:
    while True:
        first = read_line(
            MAX_CONTENT_LENGTH,
            f"MCP 单行请求超出上限 ({MAX_CONTENT_LENGTH} bytes)",
        )
        if not first:
            return None
        if first.strip():
            break
    if first.lower().startswith(b"content-length:"):
        headers = [first]
        header_bytes = len(first)
        if header_bytes > MAX_HEADER_BYTES:
            raise ValueError(f"MCP header 超出上限 ({MAX_HEADER_BYTES} bytes)")
        while True:
            if len(headers) >= MAX_HEADER_LINES:
                raise ValueError(f"MCP header 行数超出上限 ({MAX_HEADER_LINES})")
            line = read_line(
                MAX_HEADER_BYTES,
                f"MCP header 超出上限 ({MAX_HEADER_BYTES} bytes)",
            )
            if not line:
                return None
            header_bytes += len(line)
            if header_bytes > MAX_HEADER_BYTES:
                raise ValueError(f"MCP header 超出上限 ({MAX_HEADER_BYTES} bytes)")
            headers.append(line)
            if line in (b"\n", b"\r\n"):
                break
        length: int | None = None
        for header in headers:
            if header.lower().startswith(b"content-length:"):
                raw_len = header.split(b":", 1)[1].strip()
                try:
                    length = int(raw_len)
                except ValueError as exc:
                    raise ValueError("MCP Content-Length 无效") from exc
                break
        if length is None or length == 0:
            return {}
        if length < 0:
            raise ValueError("MCP Content-Length 无效")
        if length > MAX_CONTENT_LENGTH:
            raise ValueError(f"MCP Content-Length 超出上限 ({MAX_CONTENT_LENGTH} bytes)")
        payload = read_bytes(length)
        if payload is None or len(payload) != length:
            return None
    else:
        if len(first) > MAX_CONTENT_LENGTH:
            raise ValueError(f"MCP 单行请求超出上限 ({MAX_CONTENT_LENGTH} bytes)")
        payload = first
    try:
        text = payload.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError("MCP 载荷不是有效 UTF-8") from exc
    try:
        value = json.loads(text)
    except json.JSONDecodeError:
        return {}
    return value if isinstance(value, dict) else {}


def read_message(stream: Any = None, initial_ppid: int | None = None) -> dict[str, Any] | None:
    target_stream = sys.stdin.buffer if stream is None else stream
    if initial_ppid is None:
        initial_ppid = os.getppid()
    reader = _shared_raw_reader(target_stream, initial_ppid)
    if reader is None:
        return _parse_mcp_message(
            lambda limit, message: _read_bounded_line(limit, message, target_stream),
            target_stream.read,
        )
    reader.waited = 0.0

    def read_line(limit: int, message: str) -> bytes | None:
        line = reader.readline(limit + 1)
        if line is None:
            return None
        if len(line) > limit:
            raise ValueError(message)
        return line

    return _parse_mcp_message(read_line, reader.read)


def bounded_int(value: Any, default: int, minimum: int, maximum: int, label: str) -> int:
    if value is None:
        return default
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return default
        try:
            number = int(text, 10)
        except ValueError as exc:
            raise ValueError(f"{label} 必须是整数") from exc
    elif isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{label} 必须是整数")
    else:
        number = value
    if number < minimum or number > maximum:
        raise ValueError(f"{label} 必须介于 {minimum} 和 {maximum} 之间")
    return number


def capture_scope(value: Any) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ValueError("memory_capture 的 scope 必须是 user、project 或空字符串")
    scope = value.strip().lower()
    if scope not in {"", "user", "project"}:
        raise ValueError("memory_capture 的 scope 必须是 user、project 或空字符串")
    return scope


def as_list(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, list):
        return [str(item) for item in value if str(item).strip()]
    if str(value).strip():
        return [str(value)]
    return []


def schema_bounded_int(tool_name: str, field: str, value: Any) -> int:
    """Apply bounded_int using the limits declared on that tool's inputSchema."""
    spec = next(tool for tool in TOOLS if tool["name"] == tool_name)["inputSchema"]["properties"][field]
    default = int(spec["default"])
    minimum = int(spec["minimum"])
    maximum = int(spec["maximum"]) if "maximum" in spec else (1 << 31) - 1
    return bounded_int(value, default, minimum, maximum, field)


def call_tool(name: str, arguments: dict[str, Any]) -> Any:
    if name == "memory_context":
        return build_context(
            query=str(arguments.get("query") or ""),
            project=str(arguments.get("project") or ""),
            limit=schema_bounded_int("memory_context", "limit", arguments.get("limit")),
            max_chars=schema_bounded_int("memory_context", "max_chars", arguments.get("max_chars")),
            memory_type=str(arguments.get("memory_type") or ""),
        )
    if name == "memory_search":
        rows = search_notes(
            query=str(arguments.get("query") or ""),
            project=str(arguments.get("project") or ""),
            limit=bounded_int(arguments.get("limit"), 8, 1, 20, "limit"),
            memory_type=str(arguments.get("memory_type") or ""),
            include_inactive=arguments.get("include_inactive") is True,
            include_sessions=arguments.get("include_sessions") is True,
        )
        return [
            {
                "path": row["relative"],
                "title": row["title"],
                "score": row["score"],
                "project": str((row.get("metadata") or {}).get("project") or ""),
                "scope": str((row.get("metadata") or {}).get("scope") or ""),
                "type": str((row.get("metadata") or {}).get("memory_type") or (row.get("metadata") or {}).get("type") or ""),
                "updated": str((row.get("metadata") or {}).get("updated") or (row.get("metadata") or {}).get("distilled_at") or ""),
                "evidence_level": str((row.get("metadata") or {}).get("evidence_level") or ""),
                "excerpt": clean_excerpt(row["body"], 1200),
                **({"feedback_warning": row["feedback_warning"]} if "feedback_warning" in row else {}),
            }
            for row in rows
        ]
    if name == "memory_read":
        path = str(arguments.get("path") or "").strip()
        if not path:
            raise ValueError("memory_read 需要 path")
        return read_note_reference(
            path,
            max_chars=schema_bounded_int("memory_read", "max_chars", arguments.get("max_chars")),
        )
    if name == "memory_neighbors":
        path = str(arguments.get("path") or "").strip()
        if not path:
            raise ValueError("memory_neighbors 需要 path")
        return note_neighbors(
            path,
            limit=bounded_int(arguments.get("limit"), 20, 1, 50, "limit"),
            include_backlinks=bool(arguments.get("include_backlinks", True)),
        )
    if name == "memory_feedback":
        path = arguments.get("path")
        vote = arguments.get("vote")
        reason = arguments.get("reason", "")
        source = arguments.get("source", "")
        if not isinstance(path, str) or not path.strip():
            raise ValueError("memory_feedback 需要 path")
        if vote not in FEEDBACK_VOTES:
            raise ValueError(f"memory_feedback 的 vote 必须是 {'、'.join(FEEDBACK_VOTES)} 之一")
        if not isinstance(reason, str) or not isinstance(source, str):
            raise ValueError("memory_feedback 的 reason 和 source 必须是字符串")
        return record_note_feedback(path, vote, reason=reason, source=source)
    if name == "memory_health":
        return health_report(
            sample_limit=bounded_int(arguments.get("sample_limit"), 20, 1, 100, "sample_limit"),
            quick=arguments.get("quick") is True,
        )
    if name == "memory_capture":
        title = str(arguments.get("title") or "").strip()
        if not title:
            raise ValueError("memory_capture 需要 title")
        path = create_capture_intake(
            source=str(arguments.get("source") or "manual"),
            title=title,
            summary=str(arguments.get("summary") or ""),
            project=str(arguments.get("project") or ""),
            project_path=str(arguments.get("project_path") or ""),
            scope=capture_scope(arguments.get("scope", "")),
            memory_type=str(arguments.get("memory_type") or ""),
            raw_context=str(arguments.get("raw_context") or ""),
            knowledge=as_list(arguments.get("knowledge")),
            decisions=as_list(arguments.get("decisions")),
            gotchas=as_list(arguments.get("gotchas")),
            next_steps=as_list(arguments.get("next_steps")),
            tags=as_list(arguments.get("tags")),
        )
        try:
            queued = enqueue_distillation(path)
            return {
                "path": str(path),
                "queued": bool(queued.get("queued")),
                "distiller_model": FIXED_MODEL,
                "message": f"已立即写入主 Vault 的 {session_directory()}/，后台提炼完成后再写入长期知识目录",
            }
        except Exception as exc:
            return {
                "path": str(path),
                "queued": False,
                "distiller_model": FIXED_MODEL,
                "message": f"已写入主 Vault 的 {session_directory()}/；后台提炼暂未启动，可稍后重试",
                "warning": redact_text(str(exc))[:300],
            }
    if name == "memory_failure_audit":
        from operations import failure_audit_report

        return failure_audit_report()
    if name == "memory_knowledge_audit":
        from knowledge_audit import audit_report

        return audit_report()
    if name == "memory_status":
        status = status_report()
        from operations import runtime_report

        return {
            "vault": status["vault"],
            "vault_path_source": status["vault_path_source"],
            "distiller_model": FIXED_MODEL,
            "total_notes": status["total_notes"],
            "by_directory": status["by_directory"],
            "runtime": runtime_report(),
        }
    if name == "memory_sources":
        from collections import Counter
        from memory_sources import discover_sources

        rows = discover_sources(source=str(arguments.get("source") or "all"), kind=str(arguments.get("kind") or "all"))
        return {
            "files": len(rows),
            "by_source": dict(Counter(row["source"] for row in rows)),
            "by_kind": dict(Counter(row["kind"] for row in rows)),
            "sources": rows if arguments.get("include_paths") is True else [],
        }
    if name == "memory_sync":
        from memory_sync import sync_sources

        return sync_sources(
            source=str(arguments.get("source") or "all"),
            kind=str(arguments.get("kind") or "memory"),
            apply=arguments.get("apply") is True,
            limit=schema_bounded_int("memory_sync", "limit", arguments.get("limit")),
        )
    if name == "memory_sync_status":
        from memory_sync import sync_status

        return sync_status()
    raise ValueError(f"未知工具：{name}")


def main() -> int:
    initial_ppid = os.getppid()
    while True:
        try:
            request = read_message(initial_ppid=initial_ppid)
        except ValueError as exc:
            send(
                {
                    "jsonrpc": "2.0",
                    "id": None,
                    "error": {"code": -32600, "message": redact_text(str(exc))},
                }
            )
            return 0
        if request is None:
            return 0
        method = request.get("method")
        request_id = request.get("id")
        if method == "initialize":
            params = request.get("params") or {}
            send(
                {
                    "jsonrpc": "2.0",
                    "id": request_id,
                    "result": {
                        "protocolVersion": params.get("protocolVersion", "2025-03-26"),
                        "capabilities": {"tools": {}},
                        "serverInfo": SERVER_INFO,
                    },
                }
            )
        elif method in {"notifications/initialized", "notifications/cancelled"}:
            continue
        elif method == "ping":
            send({"jsonrpc": "2.0", "id": request_id, "result": {}})
        elif method == "tools/list":
            send({"jsonrpc": "2.0", "id": request_id, "result": {"tools": TOOLS}})
        elif method == "tools/call":
            params = request.get("params") or {}
            name = str(params.get("name") or "")
            arguments = params.get("arguments") or {}
            try:
                result = call_tool(name, arguments)
                text = json.dumps(result, ensure_ascii=False, indent=2)
                send(
                    {
                        "jsonrpc": "2.0",
                        "id": request_id,
                        "result": {"content": [{"type": "text", "text": text}]},
                    }
                )
            except Exception as exc:
                send(
                    {
                    "jsonrpc": "2.0",
                    "id": request_id,
                    "error": {"code": -32000, "message": redact_text(str(exc))},
                }
                )
        elif request_id is not None:
            send(
                {
                    "jsonrpc": "2.0",
                    "id": request_id,
                    "error": {"code": -32601, "message": f"不支持的方法：{method}"},
                }
            )


if __name__ == "__main__":
    raise SystemExit(main())
