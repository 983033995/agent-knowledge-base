"""Incremental SQLite FTS5 search index and hybrid CJK/code scorer."""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import sqlite3
from pathlib import Path
from typing import Any, Callable, Iterable

SEARCH_EXCERPT_CHARS = 1200
INDEX_SCHEMA_VERSION = 1
_DISABLE_CJK_FRAGMENTS = False

_CJK_SPAN_RE = re.compile(r"[\u3400-\u9fff]+")
_TOKEN_RE = re.compile(r"[0-9a-zA-Z\u3400-\u9fff_.-]+")
_ALNUM_RE = re.compile(r"[0-9a-zA-Z]+")
_CAMEL_RE = re.compile(r"[A-Z]+(?=[A-Z][a-z0-9]|$)|[A-Z]?[a-z]+|[0-9]+")

_CJK_STOPWORDS = frozenset({
    "如何", "怎么", "怎样", "什么", "哪些", "哪个", "为什么", "是否", "能否",
    "一个", "一种", "一些", "所有", "任何", "其他", "其它", "这个", "那个",
    "不是", "不能", "不要", "不可", "不会", "没有", "已经", "正在", "将要",
    "可以", "应该", "需要", "必须", "只能", "只是", "还是", "或者", "以及",
    "因为", "所以", "如果", "但是", "虽然", "对于", "关于", "通过", "进行",
    "使用", "之间", "之后", "以后", "之前", "以前", "时候", "情况", "问题",
    "区别", "一样", "不同", "相同", "里面", "其中", "这里", "那里", "自己",
    "我们", "你们", "他们", "它们", "这样", "那样", "这么", "那么", "比较",
    "变成", "作为", "成为", "具有", "包含", "属于", "来自",
})

# Generic software-engineering & knowledge-base bilingual concept lexicon.
# Used for query-time cross-lingual recall; weighted below direct matches.
_BILINGUAL_CONCEPTS: tuple[tuple[tuple[str, ...], tuple[str, ...]], ...] = (
    (("双链", "双链关系"), ("wikilink", "wikilinks", "backlinks")),
    (("反向链接",), ("backlinks", "backlink", "wikilink")),
    (("出链",), ("outgoing", "links", "wikilink")),
    (("链接",), ("link", "links", "wikilink", "backlinks")),
    (("歧义",), ("ambiguous",)),
    (("邻居", "邻域"), ("neighbors", "neighbor")),
    (("脱敏", "打码"), ("redact", "redacted", "redaction")),
    (("隐私", "私密"), ("privacy", "private")),
    (("敏感",), ("private", "secret", "secrets", "sensitive", "redact")),
    (("密钥", "凭证", "凭据"), ("key", "secret", "token", "password", "credential")),
    (("原子",), ("atomic", "commit")),
    (("变更", "修改", "改动"), ("changed", "modified", "updated")),
    (("未变更", "不变", "没变"), ("unchanged",)),
    (("回填",), ("backfill", "history")),
    (("概览", "总览"), ("overview", "summary")),
    (("作用域", "范围"), ("scope", "project_path")),
    (("退避",), ("backoff", "exponential")),
    (("重试",), ("retry",)),
    (("游标",), ("cursor",)),
    (("客户端",), ("client", "clients")),
    (("空查询",), ("empty", "query", "no", "match")),
    (("查询", "检索", "搜索"), ("query", "search", "retrieval")),
    (("排序",), ("ranking", "sort", "score")),
    (("权重", "加分"), ("score", "bonus", "weight")),
    (("缓存",), ("cache", "cached", "mtime")),
    (("目录",), ("directory", "directories")),
    (("日志",), ("log", "logs")),
    (("校验", "验证"), ("validation", "verify", "check")),
    (("模型",), ("model",)),
    (("提炼",), ("distill", "distiller", "distilled")),
    (("会话",), ("session", "conversation", "transcript")),
    (("启动",), ("start", "sessionstart", "lifecycle")),
    (("结束",), ("end", "stop", "sessionend")),
    (("上下文",), ("context",)),
    (("召回",), ("recall", "context", "search")),
    (("注入",), ("inject", "injection", "recalled")),
    (("工具",), ("tool", "tools", "mcp")),
    (("机制",), ("hook", "lifecycle", "mechanism")),
    (("规范", "契约", "协议"), ("schema", "contract", "protocol")),
    (("并发", "调用期间"), ("concurrent", "inflight", "claim")),
    (("冲突",), ("conflict",)),
    (("恢复",), ("recovery", "retry")),
    (("隔离",), ("isolation", "isolated", "quarantine")),
    (("夹具",), ("fixture",)),
    (("快照",), ("snapshot", "claim")),
    (("指纹", "哈希"), ("hash", "fingerprint")),
    (("正文",), ("body", "content")),
    (("标题",), ("title",)),
    (("保存", "存储", "留存"), ("local", "save", "store", "persist")),
    (("本地",), ("local",)),
    (("个人",), ("user", "personal", "private")),
    (("公开",), ("public",)),
    (("错误", "报错", "失败"), ("error", "failed", "failure")),
    (("网络",), ("network", "connection")),
    (("超时",), ("timeout", "timed")),
    (("断连", "断开"), ("disconnected", "closed", "reset")),
    (("一致性",), ("atomic", "commit", "consistency")),
    (("旧版本", "过期"), ("old", "stale", "legacy", "superseded")),
    (("数据库",), ("database", "sqlite")),
    (("绝对路径",), ("absolute", "path")),
    (("路径",), ("path",)),
    (("同名",), ("same", "basename")),
    (("项目",), ("project", "workspace")),
    (("全文",), ("full", "body", "content")),
    (("关系",), ("relations", "links", "neighbors")),
    (("共享",), ("shared", "share", "user")),
    (("边界",), ("boundary", "scope", "limit")),
    (("统一",), ("unified",)),
    (("映射",), ("map", "mapping")),
    (("状态",), ("status", "state")),
    (("迁移",), ("migration", "migrate")),
    (("备份",), ("backup",)),
    (("只读",), ("readonly", "read", "only")),
    (("损坏",), ("corruption", "malformed")),
    (("锁",), ("lock",)),
    (("工作区",), ("workspace",)),
    (("经验", "知识"), ("experience", "knowledge")),
    (("记忆",), ("memory", "memories")),
    (("服务端", "接口", "端点"), ("server", "endpoint", "api")),
    (("服务器",), ("server", "vps")),
    (("重复",), ("duplicate", "repeat")),
)

_ZH_TO_EN: dict[str, tuple[str, ...]] = {}
_EN_TO_ZH: dict[str, tuple[str, ...]] = {}
for _zh_list, _en_list in _BILINGUAL_CONCEPTS:
    for _zh in _zh_list:
        _ZH_TO_EN[_zh] = tuple(dict.fromkeys((*_ZH_TO_EN.get(_zh, ()), *_en_list)))
    for _en in _en_list:
        _EN_TO_ZH[_en] = tuple(dict.fromkeys((*_EN_TO_ZH.get(_en, ()), *_zh_list)))

_GENERIC_EXPANSION_WORDS = frozenset({"项目", "模型", "记忆", "知识", "经验", "内容", "问题"})


def _is_cjk(char: str) -> bool:
    return "\u3400" <= char <= "\u9fff"


def _split_identifier(token: str) -> list[str]:
    parts: list[str] = []
    lowered = token.lower()
    if lowered:
        parts.append(lowered)
    for chunk in re.split(r"[_\-.]+", token):
        if not chunk:
            continue
        chunk_lower = chunk.lower()
        if chunk_lower not in parts:
            parts.append(chunk_lower)
        camel = [m.group(0).lower() for m in _CAMEL_RE.finditer(chunk) if m.group(0)]
        if len(camel) > 1:
            for item in camel:
                if item not in parts:
                    parts.append(item)
    return parts


def extract_index_tokens(text: str) -> str:
    """Produce space-separated search tokens for FTS5 indexing."""
    if not text:
        return ""
    tokens: list[str] = []
    for raw in _TOKEN_RE.findall(text):
        for span in _CJK_SPAN_RE.finditer(raw):
            cjk = span.group(0)
            length = len(cjk)
            if length == 1:
                tokens.append(cjk)
            else:
                if length <= 4:
                    tokens.append(cjk)
                for idx in range(length - 1):
                    tokens.append(cjk[idx : idx + 2])
                if length >= 3:
                    for idx in range(length - 2):
                        tokens.append(cjk[idx : idx + 3])
        for match in _ALNUM_RE.finditer(raw):
            sub_source = raw
            break
        else:
            sub_source = ""
        if sub_source:
            stripped = _CJK_SPAN_RE.sub(" ", raw)
            for piece in stripped.split():
                clean = piece.strip("_.-")
                if not clean:
                    continue
                tokens.extend(_split_identifier(clean))
    return " ".join(tokens)


def parse_query(query: str) -> dict[str, Any]:
    """Parse user query into exact terms, CJK n-grams, and bilingual expansions."""
    raw = (query or "").strip()
    if not raw:
        return {
            "raw": "",
            "latin_exact": [],
            "latin_subwords": [],
            "cjk_spans": [],
            "cjk_bigrams": [],
            "cjk_trigrams": [],
            "substantive_cjk_chars": 0,
            "expansions": [],
            "fts_terms": [],
        }

    latin_exact: list[str] = []
    latin_subwords: list[str] = []
    cjk_spans: list[str] = []
    cjk_bigrams: list[str] = []
    cjk_trigrams: list[str] = []

    for piece in re.findall(r"[0-9a-zA-Z\u3400-\u9fff_.-]+", raw):
        for match in _CJK_SPAN_RE.finditer(piece):
            span = match.group(0)
            cjk_spans.append(span)
            if not _DISABLE_CJK_FRAGMENTS:
                length = len(span)
                if length >= 2:
                    for idx in range(length - 1):
                        bg = span[idx : idx + 2]
                        if bg not in _CJK_STOPWORDS and bg not in cjk_bigrams:
                            cjk_bigrams.append(bg)
                if length >= 3:
                    for idx in range(length - 2):
                        tg = span[idx : idx + 3]
                        if tg not in cjk_trigrams:
                            cjk_trigrams.append(tg)
        non_cjk = _CJK_SPAN_RE.sub(" ", piece)
        for item in non_cjk.split():
            cleaned = item.strip("_.-").lower()
            if not cleaned:
                continue
            if cleaned not in latin_exact:
                latin_exact.append(cleaned)
            for sub in _split_identifier(item.strip("_.-")):
                if sub != cleaned and sub not in latin_subwords:
                    latin_subwords.append(sub)

    substantive_chars = 0
    for span in cjk_spans:
        if len(span) == 1:
            substantive_chars += 1
            continue
        covered = [False] * len(span)
        for idx in range(len(span) - 1):
            if span[idx : idx + 2] not in _CJK_STOPWORDS:
                covered[idx] = True
                covered[idx + 1] = True
        substantive_chars += sum(covered)

    expansions: list[tuple[str, str, bool]] = []  # (source_term, target_term, is_generic)
    seen_exp: set[tuple[str, str]] = set()
    if not _DISABLE_CJK_FRAGMENTS:
        for span in cjk_spans:
            for zh_key, en_targets in _ZH_TO_EN.items():
                if zh_key in span:
                    generic = zh_key in _GENERIC_EXPANSION_WORDS
                    for target in en_targets:
                        pair = (zh_key, target)
                        if pair not in seen_exp:
                            seen_exp.add(pair)
                            expansions.append((zh_key, target, generic))
        for tok in [*latin_exact, *latin_subwords]:
            for zh_target in _EN_TO_ZH.get(tok, ()):
                pair = (tok, zh_target)
                if pair not in seen_exp:
                    seen_exp.add(pair)
                    expansions.append((tok, zh_target, False))

    fts_terms: list[str] = []
    for term in [*latin_exact, *latin_subwords, *cjk_trigrams, *cjk_bigrams]:
        if term and term not in fts_terms:
            fts_terms.append(term)
    for span in cjk_spans:
        if len(span) == 1 and span not in fts_terms:
            fts_terms.append(span)
    for _, target, _ in expansions:
        if target and target not in fts_terms:
            fts_terms.append(target)

    return {
        "raw": raw,
        "latin_exact": latin_exact,
        "latin_subwords": latin_subwords,
        "cjk_spans": cjk_spans,
        "cjk_bigrams": cjk_bigrams,
        "cjk_trigrams": cjk_trigrams,
        "substantive_cjk_chars": substantive_chars,
        "expansions": expansions,
        "fts_terms": fts_terms,
    }


def _ordered_cjk_fragment_hits(span: str, haystack: str) -> int:
    if len(span) < 5:
        return 0
    fragments = [span[idx : idx + 3] for idx in range(len(span) - 2)]
    cursor = 0
    hits = 0
    for fragment in fragments:
        pos = haystack.find(fragment, cursor)
        if pos >= 0:
            hits += 1
            cursor = pos + 1
    return hits


def _term_boundary_or_substr(term: str, text: str) -> bool:
    return bool(term) and term in text


def score_note_record(
    *,
    title_lower: str,
    haystack_lower: str,
    relative: str,
    metadata: dict[str, Any],
    parsed_query: dict[str, Any],
    project_lower: str,
    prefixes: tuple[str, str, str, str],
) -> int:
    """Compute deterministic relevance score with coverage noise rejection."""
    patterns_prefix, knowledge_prefix, decisions_prefix, session_prefix = prefixes

    if not parsed_query["raw"]:
        score = 1
    else:
        score = 0
        direct_latin_hits = 0
        subword_latin_hits = 0
        title_direct_hits = 0

        for tok in parsed_query["latin_exact"]:
            if tok in title_lower:
                score += 18
                direct_latin_hits += 1
                title_direct_hits += 1
            elif tok in haystack_lower:
                score += 8
                direct_latin_hits += 1

        for tok in parsed_query["latin_subwords"]:
            if len(tok) < 2:
                continue
            if tok in title_lower:
                score += 8
                subword_latin_hits += 1
                title_direct_hits += 1
            elif tok in haystack_lower:
                score += 4
                subword_latin_hits += 1

        matched_cjk_spans = 0
        matched_trigrams = 0
        matched_bigrams: set[str] = set()
        for span in parsed_query["cjk_spans"]:
            if len(span) <= 4 and span in title_lower:
                score += 18
                matched_cjk_spans += 1
                title_direct_hits += 1
            elif len(span) <= 4 and span in haystack_lower:
                score += 9
                matched_cjk_spans += 1
            elif len(span) >= 5 and not _DISABLE_CJK_FRAGMENTS:
                if span in title_lower:
                    score += 22
                    matched_cjk_spans += 1
                    title_direct_hits += 1
                elif span in haystack_lower:
                    score += 12
                    matched_cjk_spans += 1
                else:
                    t_hits = _ordered_cjk_fragment_hits(span, title_lower)
                    b_hits = _ordered_cjk_fragment_hits(span, haystack_lower)
                    if t_hits >= 2:
                        score += 12 + min(8, t_hits * 2)
                        matched_trigrams += t_hits
                    elif b_hits >= 2:
                        score += 7 + min(6, b_hits)
                        matched_trigrams += b_hits
            elif len(span) >= 5:
                if span in title_lower:
                    score += 22
                    matched_cjk_spans += 1
                    title_direct_hits += 1
                elif span in haystack_lower:
                    score += 12
                    matched_cjk_spans += 1

        for tg in parsed_query["cjk_trigrams"]:
            if tg in title_lower:
                score += 9
                matched_trigrams += 1
            elif tg in haystack_lower:
                score += 4
                matched_trigrams += 1

        for bg in parsed_query["cjk_bigrams"]:
            if bg in title_lower:
                score += 6
                matched_bigrams.add(bg)
            elif bg in haystack_lower:
                score += 3
                matched_bigrams.add(bg)

        # Cross-lingual concept hits (smaller than direct lexical matches).
        matched_exp_sources: set[str] = set()
        non_generic_exp_hits = 0
        generic_exp_hits = 0
        for src, target, is_generic in parsed_query["expansions"]:
            if target in title_lower or target in haystack_lower:
                in_title = target in title_lower
                if src not in matched_exp_sources:
                    matched_exp_sources.add(src)
                    if is_generic:
                        score += 2 if in_title else 1
                        generic_exp_hits += 1
                    else:
                        score += 10 if in_title else 5
                        if src not in matched_bigrams:
                            non_generic_exp_hits += 1

        # Compute substantive CJK character coverage across direct + expansion hits.
        covered_cjk = 0
        non_generic_covered_cjk = 0
        for span in parsed_query["cjk_spans"]:
            if len(span) == 1:
                if span in haystack_lower:
                    covered_cjk += 1
                    non_generic_covered_cjk += 1
                continue
            flags = [False] * len(span)
            ng_flags = [False] * len(span)
            for idx in range(len(span) - 1):
                bg = span[idx : idx + 2]
                if bg in matched_bigrams:
                    flags[idx] = True
                    flags[idx + 1] = True
                    if bg not in _GENERIC_EXPANSION_WORDS:
                        ng_flags[idx] = True
                        ng_flags[idx + 1] = True
            for src in matched_exp_sources:
                if len(src) >= 2 and src in span and _is_cjk(src[0]):
                    pos = 0
                    while True:
                        idx = span.find(src, pos)
                        if idx < 0:
                            break
                        for offset in range(idx, idx + len(src)):
                            flags[offset] = True
                            if src not in _GENERIC_EXPANSION_WORDS:
                                ng_flags[offset] = True
                        pos = idx + 1
            covered_cjk += sum(flags)
            non_generic_covered_cjk += sum(ng_flags)

        substantive = parsed_query["substantive_cjk_chars"]
        cjk_coverage = (covered_cjk / substantive) if substantive > 0 else 0.0
        ng_coverage = (non_generic_covered_cjk / substantive) if substantive > 0 else 0.0

        has_direct_latin = direct_latin_hits > 0
        has_subword_latin = subword_latin_hits > 0
        has_direct_cjk = (matched_cjk_spans > 0) or (matched_trigrams > 0) or (len(matched_bigrams) > 0)

        if not (has_direct_latin or has_subword_latin or has_direct_cjk or non_generic_exp_hits > 0):
            return 0

        # Noise gate: reject accidental single-bigram or sparse generic overlap on multi-word CJK queries.
        if substantive >= 5 and not has_direct_latin and not has_subword_latin and matched_trigrams == 0 and matched_cjk_spans == 0:
            if ng_coverage < 0.35:
                return 0
            if cjk_coverage < 0.45 and non_generic_exp_hits == 0:
                return 0
            if len(matched_bigrams) == 0 and non_generic_exp_hits == 1 and generic_exp_hits == 0 and substantive >= 6:
                return 0
            if cjk_coverage < 0.40 and len(matched_bigrams) <= 1 and non_generic_exp_hits == 0:
                return 0
        if substantive >= 6 and not has_direct_latin and matched_cjk_spans == 0 and matched_trigrams == 0:
            non_generic_bigrams = {bg for bg in matched_bigrams if bg not in _GENERIC_EXPANSION_WORDS}
            if not non_generic_bigrams and non_generic_exp_hits < 2 and cjk_coverage < 0.55:
                return 0

        if title_direct_hits >= 2:
            score += 6

    if relative.startswith(patterns_prefix):
        score += 10
    elif relative.startswith(knowledge_prefix):
        score += 8
    elif relative.startswith(decisions_prefix):
        score += 7
    elif relative.startswith(session_prefix):
        score -= 1
    if project_lower and str(metadata.get("project") or "").lower().strip() == project_lower:
        score += 8
    if project_lower and (
        metadata.get("context_role") == "project-overview"
        or metadata.get("project_overview") is True
    ):
        score += 4
    return score


def search_index_db_path(base_index_path: Path) -> Path:
    path = Path(base_index_path).expanduser()
    if path.suffix.lower() in {".sqlite3", ".db"}:
        return path
    if path.suffix:
        return path.with_suffix(".sqlite3")
    return Path(str(path) + ".sqlite3")


def _fts5_supported(connection: sqlite3.Connection) -> bool:
    try:
        rows = connection.execute("PRAGMA compile_options").fetchall()
        if any("FTS5" in str(row[0]).upper() for row in rows):
            return True
        connection.execute("CREATE VIRTUAL TABLE temp._fts5_probe USING fts5(x)")
        connection.execute("DROP TABLE temp._fts5_probe")
        return True
    except sqlite3.Error:
        return False


def _open_index_db(db_path: Path, *, writable: bool) -> sqlite3.Connection | None:
    if db_path.is_symlink():
        raise ValueError("检索索引数据库不可为软链接")
    if not writable and not db_path.exists():
        return None
    if writable:
        db_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            fd = os.open(str(db_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            pass
        else:
            os.close(fd)
    mode = "rw" if writable else "ro"
    conn = sqlite3.connect(db_path.as_uri() + f"?mode={mode}", uri=True, isolation_level=None, timeout=5)
    try:
        conn.execute("PRAGMA busy_timeout=5000")
        if writable:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
        return conn
    except BaseException:
        conn.close()
        raise


def _ensure_schema(conn: sqlite3.Connection, vault: Path) -> bool:
    """Create or reset the search index schema if version/vault changed. Return fts5_enabled."""
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    fts5 = _fts5_supported(conn)
    if version == INDEX_SCHEMA_VERSION:
        row = conn.execute("SELECT value FROM meta WHERE key='vault'").fetchone()
        if row and row[0] == str(vault):
            fts_row = conn.execute("SELECT value FROM meta WHERE key='fts5_enabled'").fetchone()
            return bool(fts_row and fts_row[0] == "1" and fts5)

    conn.execute("BEGIN IMMEDIATE")
    try:
        for tbl in ("notes_fts", "notes", "meta"):
            conn.execute(f"DROP TABLE IF EXISTS {tbl}")
        conn.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        conn.execute(
            """CREATE TABLE notes (
                relative TEXT PRIMARY KEY,
                mtime_ns INTEGER NOT NULL,
                size INTEGER NOT NULL,
                modified REAL NOT NULL,
                title TEXT NOT NULL,
                project TEXT NOT NULL,
                project_path TEXT NOT NULL,
                scope TEXT NOT NULL,
                note_type TEXT NOT NULL,
                memory_type TEXT NOT NULL,
                status TEXT NOT NULL,
                source TEXT NOT NULL,
                managed_by TEXT NOT NULL,
                tags TEXT NOT NULL,
                excerpt TEXT NOT NULL,
                metadata_json TEXT NOT NULL,
                wikilinks_json TEXT NOT NULL,
                haystack TEXT NOT NULL
            )"""
        )
        conn.execute("CREATE INDEX idx_notes_title ON notes(title)")
        conn.execute("CREATE INDEX idx_notes_project_path ON notes(project_path)")
        conn.execute("CREATE INDEX idx_notes_status ON notes(status)")
        if fts5:
            conn.execute(
                "CREATE VIRTUAL TABLE notes_fts USING fts5(relative UNINDEXED, title_tokens, body_tokens, tokenize='unicode61')"
            )
        conn.execute("INSERT OR REPLACE INTO meta VALUES ('vault', ?)", (str(vault),))
        conn.execute("INSERT OR REPLACE INTO meta VALUES ('fts5_enabled', ?)", ("1" if fts5 else "0",))
        conn.execute(f"PRAGMA user_version={INDEX_SCHEMA_VERSION}")
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    return fts5


def _write_legacy_json_tombstone(
    base_index_path: Path,
    db_path: Path,
    vault: Path,
    *,
    atomic_write: Callable[[Path, str], None],
    now_iso: str,
) -> None:
    if base_index_path == db_path or base_index_path.suffix.lower() != ".json":
        return
    needs_write = True
    if base_index_path.exists():
        try:
            current = json.loads(base_index_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError, TypeError):
            current = None
        if (
            isinstance(current, dict)
            and current.get("version") == 3
            and current.get("backend") == "sqlite"
            and current.get("vault") == str(vault)
            and current.get("secret_policy") == "REDACTED"
        ):
            needs_write = False
    if needs_write:
        tombstone = {
            "version": 3,
            "backend": "sqlite",
            "sqlite_index": db_path.name,
            "vault": str(vault),
            "secret_policy": "REDACTED",
            "migrated_at": now_iso,
        }
        try:
            atomic_write(base_index_path, json.dumps(tombstone, ensure_ascii=False, indent=2) + "\n")
        except OSError:
            pass


def sync_index(
    *,
    vault: Path,
    base_index_path: Path,
    paths: list[Path],
    read_note_fn: Callable[[Path], tuple[dict[str, Any], str]],
    redact_value_fn: Callable[[Any], Any],
    redact_text_fn: Callable[[str], str],
    note_title_fn: Callable[[Path, dict[str, Any]], str],
    note_text_fn: Callable[[Path, dict[str, Any], str], str],
    clean_excerpt_fn: Callable[[str, int], str],
    wikilink_targets_fn: Callable[[str], list[str]],
    atomic_write_fn: Callable[[Path, str], None],
    now_iso: str,
    scoped_directories: list[str] | None = None,
) -> tuple[Path, bool]:
    """Incrementally sync changed Markdown files into the SQLite FTS5 index."""
    db_path = search_index_db_path(base_index_path)
    _write_legacy_json_tombstone(base_index_path, db_path, vault, atomic_write=atomic_write_fn, now_iso=now_iso)

    conn = _open_index_db(db_path, writable=True)
    assert conn is not None
    try:
        try:
            fts5 = _ensure_schema(conn, vault)
            existing = {
                row[0]: (row[1], row[2])
                for row in conn.execute("SELECT relative, mtime_ns, size FROM notes")
            }
        except sqlite3.DatabaseError:
            conn.close()
            try:
                db_path.unlink(missing_ok=True)
            except OSError:
                pass
            conn = _open_index_db(db_path, writable=True)
            assert conn is not None
            fts5 = _ensure_schema(conn, vault)
            existing = {}

        seen: set[str] = set()
        updates: list[tuple[Any, ...]] = []
        fts_updates: list[tuple[str, str, str]] = []

        for path in paths:
            try:
                relative = path.relative_to(vault).as_posix()
                info = path.stat()
            except (OSError, ValueError):
                continue
            seen.add(relative)
            mtime_ns = int(info.st_mtime_ns)
            size = int(info.st_size)
            modified = float(info.st_mtime)
            prev = existing.get(relative)
            if prev is not None and prev == (mtime_ns, size):
                continue

            try:
                metadata, body = read_note_fn(path)
            except (OSError, ValueError, UnicodeError):
                continue
            clean_meta = redact_value_fn(metadata) if isinstance(metadata, dict) else {}
            if not isinstance(clean_meta, dict):
                clean_meta = {}
            clean_body = redact_text_fn(body)
            title = note_title_fn(path, clean_meta)
            project = str(clean_meta.get("project") or "")
            project_path = str(clean_meta.get("project_path") or clean_meta.get("project_key") or "")
            resolved_pp = ""
            if project_path:
                try:
                    resolved_pp = str(Path(project_path).expanduser().resolve())
                except OSError:
                    resolved_pp = ""
            scope = str(clean_meta.get("scope") or "")
            note_type = str(clean_meta.get("type") or "")
            memory_type = str(clean_meta.get("memory_type") or "")
            status = str(clean_meta.get("status") or "active")
            source = str(clean_meta.get("source") or "")
            managed_by = str(clean_meta.get("managed_by") or "")
            tags = str(clean_meta.get("tags") or "")
            excerpt = clean_excerpt_fn(clean_body, SEARCH_EXCERPT_CHARS)
            haystack = note_text_fn(path, clean_meta, clean_body)
            links = wikilink_targets_fn(clean_body)
            meta_json = json.dumps(clean_meta, ensure_ascii=False, separators=(",", ":"))
            links_json = json.dumps(links, ensure_ascii=False, separators=(",", ":"))
            title_tok = extract_index_tokens(f"{title} {project} {tags}")
            body_tok = extract_index_tokens(clean_body)
            updates.append((
                relative, mtime_ns, size, modified, title, project, resolved_pp, scope,
                note_type, memory_type, status, source, managed_by, tags, excerpt,
                meta_json, links_json, haystack,
            ))
            if fts5:
                fts_updates.append((relative, title_tok, body_tok))

        # Prune deleted files within scanned scope.
        stale: list[str] = []
        if scoped_directories:
            prefixes = [d.replace("\\", "/").strip("/") for d in scoped_directories if str(d).strip()]
            for rel in existing:
                if rel in seen:
                    continue
                if any(rel == p or rel.startswith(p + "/") for p in prefixes):
                    if not (vault / rel).is_file():
                        stale.append(rel)
        else:
            for rel in existing:
                if rel not in seen and not (vault / rel).is_file():
                    stale.append(rel)

        if updates or stale:
            conn.execute("BEGIN IMMEDIATE")
            try:
                if stale:
                    conn.executemany("DELETE FROM notes WHERE relative=?", [(rel,) for rel in stale])
                    if fts5:
                        conn.executemany("DELETE FROM notes_fts WHERE relative=?", [(rel,) for rel in stale])
                if updates:
                    conn.executemany(
                        """INSERT OR REPLACE INTO notes (
                            relative, mtime_ns, size, modified, title, project, project_path, scope,
                            note_type, memory_type, status, source, managed_by, tags, excerpt,
                            metadata_json, wikilinks_json, haystack
                        ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                        updates,
                    )
                    if fts5:
                        conn.executemany(
                            "DELETE FROM notes_fts WHERE relative=?",
                            [(row[0],) for row in fts_updates],
                        )
                        conn.executemany(
                            "INSERT INTO notes_fts (relative, title_tokens, body_tokens) VALUES (?,?,?)",
                            fts_updates,
                        )
                conn.commit()
            except BaseException:
                conn.rollback()
                raise
        return db_path, fts5
    finally:
        conn.close()


def _fts_match_expression(parsed_query: dict[str, Any]) -> str:
    clauses: list[str] = []
    for tok in [*parsed_query["latin_exact"], *parsed_query["latin_subwords"]]:
        for piece in re.findall(r"[0-9a-zA-Z_]+", tok):
            if len(piece) >= 4:
                clauses.append(f'"{piece}"*')
            else:
                clauses.append(f'"{piece}"')
    for term in [*parsed_query["cjk_trigrams"], *parsed_query["cjk_bigrams"]]:
        safe = "".join(ch for ch in term if _is_cjk(ch))
        if safe:
            clauses.append(f'"{safe}"')
    for span in parsed_query["cjk_spans"]:
        if len(span) == 1:
            clauses.append(f'"{span}"')
    for _, target, _ in parsed_query["expansions"]:
        if _CJK_SPAN_RE.search(target):
            for span in _CJK_SPAN_RE.findall(target):
                if len(span) <= 4:
                    clauses.append(f'"{span}"')
                else:
                    for idx in range(len(span) - 1):
                        clauses.append(f'"{span[idx:idx+2]}"')
        else:
            for piece in re.findall(r"[0-9a-zA-Z_]+", target):
                clauses.append(f'"{piece}"')
    deduped = list(dict.fromkeys(clauses))
    return " OR ".join(deduped[:96])


def query_candidates(
    db_path: Path,
    fts5: bool,
    *,
    parsed_query: dict[str, Any],
    directories: Iterable[str] | None = None,
    project: str = "",
    memory_type: str = "",
    include_inactive: bool = False,
    include_sessions: bool = False,
    candidate_limit: int = 2000,
) -> list[dict[str, Any]]:
    """Fetch candidate rows from SQLite index using FTS5 MATCH or metadata scan."""
    conn = _open_index_db(db_path, writable=False)
    if conn is None:
        return []
    try:
        where_clauses: list[str] = []
        params: list[Any] = []
        if directories:
            dir_clauses: list[str] = []
            for directory in directories:
                norm = str(directory).replace("\\", "/").strip("/")
                if not norm:
                    continue
                dir_clauses.append("(n.relative = ? OR n.relative LIKE ?)")
                params.extend([norm, norm + "/%"])
            if dir_clauses:
                where_clauses.append(f"({' OR '.join(dir_clauses)})")

        if not include_inactive:
            where_clauses.append("n.status NOT IN ('superseded', 'revoked', 'conflict', 'ignored', 'pending')")
        requested_type = memory_type.casefold()
        if requested_type not in {"validation", "test-fixture"}:
            where_clauses.append("lower(n.note_type) NOT IN ('validation', 'test-fixture')")
            where_clauses.append("lower(n.memory_type) NOT IN ('validation', 'test-fixture')")
        if not include_sessions:
            where_clauses.append("n.note_type != 'session-evidence'")
        if project.strip():
            project_path = Path(project.strip())
            if project_path.is_absolute():
                try:
                    resolved = str(project_path.expanduser().resolve())
                    where_clauses.append(
                        "(n.project_path = ? OR (n.scope != 'project' AND n.project = '' AND n.project_path = ''))"
                    )
                    params.append(resolved)
                except OSError:
                    pass

        filter_sql = " AND ".join(where_clauses) if where_clauses else "1=1"

        rows = []
        if parsed_query["raw"] and fts5:
            match_expr = _fts_match_expression(parsed_query)
            if not match_expr:
                return []
            sql = f"""
                SELECT n.relative, n.modified, n.title, n.excerpt, n.metadata_json, n.haystack,
                       bm25(notes_fts, 4.0, 1.0) AS fts_rank
                FROM notes_fts
                JOIN notes n ON n.relative = notes_fts.relative
                WHERE notes_fts MATCH ? AND {filter_sql}
                ORDER BY fts_rank ASC, n.modified DESC
                LIMIT ?
            """
            rows = conn.execute(sql, [match_expr, *params, max(200, candidate_limit)]).fetchall()
        elif parsed_query["raw"]:
            sql = f"""
                SELECT n.relative, n.modified, n.title, n.excerpt, n.metadata_json, n.haystack, 0.0
                FROM notes n
                WHERE {filter_sql}
                ORDER BY n.modified DESC
            """
            rows = conn.execute(sql, params).fetchall()
        else:
            sql = f"""
                SELECT n.relative, n.modified, n.title, n.excerpt, n.metadata_json, '', 0.0
                FROM notes n
                WHERE {filter_sql}
                ORDER BY n.modified DESC
            """
            rows = conn.execute(sql, params).fetchall()

        results: list[dict[str, Any]] = []
        for rel, modified, title, excerpt, meta_json, haystack, _ in rows:
            try:
                metadata = json.loads(meta_json)
            except json.JSONDecodeError:
                metadata = {}
            results.append({
                "relative": rel,
                "modified": float(modified),
                "title": title,
                "excerpt": excerpt,
                "metadata": metadata if isinstance(metadata, dict) else {},
                "haystack": haystack,
            })
        return results
    finally:
        conn.close()


def lookup_reference_candidates(db_path: Path, reference_key: str) -> list[str]:
    """Find candidate relative paths by case-insensitive relative path, filename, stem, or title."""
    conn = _open_index_db(db_path, writable=False)
    if conn is None:
        return []
    try:
        key = reference_key.replace("\\", "/").strip("/").casefold()
        candidates_keys = {key}
        if not key.endswith(".md"):
            candidates_keys.add(f"{key}.md")
        matches: list[str] = []
        for rel, title in conn.execute("SELECT relative, title FROM notes"):
            norm = rel.replace("\\", "/").casefold()
            norm_no_ext = norm[:-3] if norm.endswith(".md") else norm
            name = norm.rsplit("/", 1)[-1]
            stem = name[:-3] if name.endswith(".md") else name
            title_cf = (title or "").casefold()
            if candidates_keys & {norm, norm_no_ext, name, stem, title_cf}:
                matches.append(rel)
        return list(dict.fromkeys(matches))
    finally:
        conn.close()


def load_link_graph_rows(db_path: Path) -> dict[str, dict[str, Any]]:
    """Load cached title, metadata summary, and wikilinks for all indexed notes."""
    conn = _open_index_db(db_path, writable=False)
    if conn is None:
        return {}
    try:
        graph: dict[str, dict[str, Any]] = {}
        for rel, title, meta_json, links_json, excerpt in conn.execute(
            "SELECT relative, title, metadata_json, wikilinks_json, excerpt FROM notes"
        ):
            try:
                metadata = json.loads(meta_json)
            except json.JSONDecodeError:
                metadata = {}
            try:
                links = json.loads(links_json)
            except json.JSONDecodeError:
                links = []
            graph[rel] = {
                "title": title,
                "metadata": metadata if isinstance(metadata, dict) else {},
                "wikilinks": links if isinstance(links, list) else [],
                "excerpt": excerpt,
            }
        return graph
    finally:
        conn.close()
