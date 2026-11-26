"""Incremental SQLite FTS5 search index and hybrid CJK/code scorer."""

from __future__ import annotations

import datetime as dt
import fcntl
import json
import os
import re
import sqlite3
from contextlib import closing, contextmanager
from itertools import islice
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator

SEARCH_EXCERPT_CHARS = 1200
INDEX_SCHEMA_VERSION = 4
DEFAULT_CANDIDATE_LIMIT = 2000
MAX_CANDIDATE_BATCHES = 4
TEST_FIXTURE_TYPES = ("test-fixture", "test_fixture")
VALIDATION_FIXTURE_TYPES = ("validation", *TEST_FIXTURE_TYPES)
CANONICAL_FIXTURE_TYPES = frozenset({"validation", "test-fixture"})
_DISABLE_CJK_FRAGMENTS = False
FEEDBACK_SCORES = {"helpful": 3, "outdated": -5, "irrelevant": -5}
_ISO_FRACTION = re.compile(r"[.,](\d+)(?=[+-]|Z$|$)")
_ISO_SHORT_OFFSET = re.compile(r"([+-]\d{2})(\d{2})?$")


def note_is_expired(value: Any, now: dt.datetime) -> bool:
    if not isinstance(value, str) or not (value := value.strip()):
        return False
    try:
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
            return now.date() > dt.date.fromisoformat(value)
        # Python 3.9 only accepts colon offsets and 3 or 6 fractional digits.
        value = value[:10] + _ISO_SHORT_OFFSET.sub(
            lambda part: part[1] + ":" + (part[2] or "00"), value[10:],
        )
        value = _ISO_FRACTION.sub(lambda part: "." + part[1][:6].ljust(6, "0"), value)
        cutoff = dt.datetime.fromisoformat(value[:-1] + "+00:00" if value.endswith("Z") else value)
    except ValueError:
        return False
    return (now if cutoff.tzinfo is not None else now.replace(tzinfo=None)) > cutoff


def is_user_overview(metadata: dict[str, Any]) -> bool:
    pinned = str(metadata.get("pinned") or "").strip().casefold()
    return str(metadata.get("scope") or "").strip().casefold() == "user" and (
        str(metadata.get("context_role") or "").strip().casefold() == "user-overview"
        or pinned in {"true", "1", "yes", "on"}
    )


def is_model_extracted(metadata: dict[str, Any]) -> bool:
    return (
        metadata.get("managed_by") == "akb-distiller"
        or metadata.get("source") == "gemini-distiller"
        or metadata.get("evidence_level") == "model-extracted"
        or any(str(metadata.get(key) or "").strip() for key in ("extracted_by", "source_session"))
    )


def normalize_type_token(value: Any) -> str:
    """Normalize type/memory_type: strip Unicode whitespace & quotes, casefold, '_' -> '-'."""
    if value is None or isinstance(value, bool):
        return ""
    token = str(value).strip()
    for _ in range(3):
        stripped = token.strip("\"'").strip()
        if stripped == token:
            break
        token = stripped
    return token.casefold().replace("_", "-")


def memory_type_lineage_matches(output_memory_type: Any, source_memory_type: Any) -> bool:
    """Compare output and source memory_type with legacy single-sided compatibility."""
    out_type = normalize_type_token(output_memory_type)
    src_type = normalize_type_token(source_memory_type)
    if out_type and src_type:
        return out_type == src_type
    if src_type and not out_type:
        return src_type not in CANONICAL_FIXTURE_TYPES
    return True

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


class IndexUnavailable(OSError):
    """The disposable index cannot serve this request; read Markdown instead."""


class SearchIndexUnavailableError(ValueError):
    """Hook fast-recall cannot rebuild the index inline; a background warmup must do it."""


def _guard_index_path(db_path: Path) -> None:
    for path in (db_path, *db_path.parents):
        # macOS exposes these system directories through fixed aliases.
        if os.uname().sysname == "Darwin" and path in {Path("/tmp"), Path("/var")}:
            if path.is_symlink() and os.readlink(path) == "private/" + path.name:
                continue
        if path.is_symlink():
            raise IndexUnavailable(f"检索索引路径不可为软链接：{path}")
    for suffix in ("-wal", "-shm", "-journal", ".lock"):
        sidecar = db_path.with_name(db_path.name + suffix)
        if sidecar.is_symlink():
            raise IndexUnavailable(f"检索索引旁车不可为软链接：{sidecar}")


def _is_corrupt(exc: sqlite3.DatabaseError) -> bool:
    # sqlite_errorcode is only available on Python 3.11+.
    code = getattr(exc, "sqlite_errorcode", None)
    if code is not None:
        return code & 0xff in (11, 26)  # SQLITE_CORRUPT, SQLITE_NOTADB
    message = str(exc).lower()
    return any(marker in message for marker in ("malformed", "corrupt", "file is not a database"))


@contextmanager
def _index_writer(db_path: Path) -> Iterator[None]:
    _guard_index_path(db_path)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = db_path.with_name(db_path.name + ".lock")
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield
    finally:
        os.close(fd)


def _open_index_db(db_path: Path, *, writable: bool) -> sqlite3.Connection | None:
    _guard_index_path(db_path)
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
    conn = sqlite3.connect(db_path.as_uri() + f"?mode={mode}", uri=True, isolation_level=None, timeout=0.25)
    try:
        if writable:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
        return conn
    except BaseException:
        conn.close()
        raise


def _index_state(
    conn: sqlite3.Connection, vault: Path,
) -> tuple[bool, dict[str, tuple[int, int, int]]] | None:
    if conn.execute("PRAGMA user_version").fetchone()[0] != INDEX_SCHEMA_VERSION:
        return None
    meta = dict(conn.execute("SELECT key, value FROM meta"))
    if meta.get("vault") != str(vault):
        return None
    existing = {relative: (note_id, mtime, size) for note_id, relative, mtime, size in
                conn.execute("SELECT id, relative, mtime_ns, size FROM notes")}
    return meta.get("fts5_enabled") == "1", existing


def _ensure_schema(conn: sqlite3.Connection, vault: Path) -> bool:
    """Reset the disposable index when its schema or owning Vault changes."""
    fts5 = _fts5_supported(conn)

    conn.execute("BEGIN IMMEDIATE")
    try:
        for tbl in ("notes_fts", "note_aliases", "notes", "meta"):
            conn.execute(f"DROP TABLE IF EXISTS {tbl}")
        conn.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        conn.execute(
            """CREATE TABLE notes (
                id INTEGER PRIMARY KEY,
                relative TEXT NOT NULL UNIQUE,
                mtime_ns INTEGER NOT NULL,
                size INTEGER NOT NULL,
                modified REAL NOT NULL,
                title TEXT NOT NULL,
                project TEXT NOT NULL,
                project_path TEXT NOT NULL,
                scope TEXT NOT NULL,
                overview INTEGER NOT NULL,
                user_overview INTEGER NOT NULL,
                display_project TEXT NOT NULL,
                note_type TEXT NOT NULL,
                memory_type TEXT NOT NULL,
                status TEXT NOT NULL,
                valid_to TEXT NOT NULL,
                model_extracted INTEGER NOT NULL,
                source TEXT NOT NULL,
                managed_by TEXT NOT NULL,
                tags TEXT NOT NULL,
                excerpt TEXT NOT NULL,
                metadata_json TEXT NOT NULL,
                wikilinks_json TEXT NOT NULL,
                haystack TEXT NOT NULL
            )"""
        )
        conn.execute(
            """CREATE TABLE note_aliases (
                alias TEXT NOT NULL, note_id INTEGER NOT NULL,
                PRIMARY KEY (alias, note_id)
            ) WITHOUT ROWID"""
        )
        conn.execute("CREATE INDEX idx_note_aliases_note_id ON note_aliases(note_id)")
        conn.execute("CREATE INDEX idx_notes_modified ON notes(modified DESC)")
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
    if base_index_path.is_symlink():
        raise IndexUnavailable("旧检索索引不可为软链接")
    tombstone = {
        "version": 3,
        "backend": "sqlite",
        "sqlite_index": db_path.name,
        "vault": str(vault),
        "secret_policy": "REDACTED",
        "migrated_at": now_iso,
    }
    atomic_write(base_index_path, json.dumps(tombstone, ensure_ascii=False, indent=2) + "\n")


def _directory_prefix(directory: str) -> str:
    return str(directory).strip("/")


def _sync_delta(
    existing: dict[str, tuple[int, int, int]],
    entries: dict[str, tuple[Path, os.stat_result]],
    scoped: list[str] | None,
) -> tuple[list[int], list[str]]:
    prefixes = tuple(_directory_prefix(d) for d in scoped or ())
    stale = [
        note_id for rel, (note_id, _, _) in existing.items()
        if rel not in entries and (
            scoped is None or any(rel == p or rel.startswith(p + "/") or p == "." for p in prefixes)
        )
    ]
    changed = [
        rel for rel, (_, info) in entries.items()
        if rel not in existing or existing[rel][1:] != (info.st_mtime_ns, info.st_size)
    ]
    return stale, changed


def _reference_keys(relative: str, title: str) -> set[str]:
    norm = relative.replace("\\", "/").casefold()
    name = norm.rsplit("/", 1)[-1]
    return {norm, norm.removesuffix(".md"), name, name.removesuffix(".md"), title.casefold()}


def _require_index_warmup() -> None:
    os.environ["AKB_INDEX_NEEDS_WARMUP"] = "1"
    raise SearchIndexUnavailableError("index warmup required")


def _probe_fast_index(db_path: Path) -> tuple[int, bool, bool, str] | None:
    """Return (user_version, notes_readable, fts5, vault) or None when the file is unreadable."""
    conn = None
    try:
        conn = _open_index_db(db_path, writable=False)
        if conn is None:
            return None
        version_row = conn.execute("PRAGMA user_version").fetchone()
        version = int(version_row[0] if version_row else 0)
        master = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='notes'"
        ).fetchone()
        if master is None:
            return (version, False, False, "")
        conn.execute("SELECT id FROM notes LIMIT 1").fetchone()
        fts_row = conn.execute("SELECT value FROM meta WHERE key='fts5_enabled'").fetchone()
        vault_row = conn.execute("SELECT value FROM meta WHERE key='vault'").fetchone()
        fts5 = fts_row is not None and fts_row[0] == "1"
        indexed_vault = "" if vault_row is None else str(vault_row[0])
        return (version, True, fts5, indexed_vault)
    except sqlite3.DatabaseError:
        return None
    finally:
        if conn is not None:
            conn.close()


def _exclusive_lock_available(db_path: Path) -> bool:
    _guard_index_path(db_path)
    lock_path = db_path.with_name(db_path.name + ".lock")
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return False
    finally:
        os.close(fd)
    return True


def _fast_recall_existing(db_path: Path, vault: Path) -> tuple[Path, bool] | None:
    """Avoid a cold rebuild inside a hook. None means the normal sync may continue."""
    if not db_path.is_file():
        _require_index_warmup()
    probed = _probe_fast_index(db_path)
    if probed is None or probed[0] != INDEX_SCHEMA_VERSION or not probed[1] or probed[3] != str(vault):
        _require_index_warmup()
    assert probed is not None
    if not _exclusive_lock_available(db_path):
        return (db_path, probed[2])
    return None


def fast_recall_preflight(vault: Path, base_index_path: Path) -> tuple[Path, bool]:
    """Read-only cold-index gate for hook fast recall, before any Vault walk.

    Returns ``(db_path, fts5)`` when an on-disk index at the current schema
    version belongs to ``vault``. Otherwise sets ``AKB_INDEX_NEEDS_WARMUP`` and
    raises ``SearchIndexUnavailableError`` without enumerating or reading any
    Vault Markdown.
    """
    db_path = search_index_db_path(base_index_path).absolute()
    try:
        if not db_path.is_file():
            _require_index_warmup()
        probed = _probe_fast_index(db_path)
    except SearchIndexUnavailableError:
        raise
    except (IndexUnavailable, sqlite3.Error, OSError, ValueError):
        _require_index_warmup()
    if probed is None or probed[0] != INDEX_SCHEMA_VERSION or not probed[1] or probed[3] != str(vault):
        _require_index_warmup()
    assert probed is not None
    return db_path, probed[2]


def _readonly_fast_index(db_path: Path) -> tuple[Path, bool]:
    probed = _probe_fast_index(db_path)
    if probed is None or probed[0] != INDEX_SCHEMA_VERSION or not probed[1]:
        _require_index_warmup()
    assert probed is not None
    return (db_path, probed[2])


def _schema_for_sync(
    conn: sqlite3.Connection, vault: Path,
) -> tuple[bool, dict[str, tuple[int, int, int]]]:
    if os.environ.get("AKB_HOOK_FAST_RECALL") == "1":
        _require_index_warmup()
    return (_ensure_schema(conn, vault), {})


def sync_index(
    *,
    vault: Path,
    base_index_path: Path,
    paths: Iterable[Path],
    path_stats: dict[Path, os.stat_result] | None = None,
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
    db_path = search_index_db_path(base_index_path).absolute()
    entries: dict[str, tuple[Path, os.stat_result]] = {}
    for path in paths:
        try:
            relative = path.relative_to(vault).as_posix()
            entries[relative] = (path, path_stats[path] if path_stats is not None else path.stat())
        except (OSError, ValueError):
            continue

    fast_recall = os.environ.get("AKB_HOOK_FAST_RECALL") == "1"
    if fast_recall:
        fast_hit = _fast_recall_existing(db_path, vault)
        if fast_hit is not None:
            return fast_hit

    # An unchanged Vault only opens SQLite in read mode and never reads the legacy JSON.
    try:
        with _read_index(db_path) as conn:
            state = _index_state(conn, vault) if conn is not None else None
            migrated = conn is not None and _legacy_migrated(conn, base_index_path, db_path, state)
        if state is not None and migrated and not any(_sync_delta(state[1], entries, scoped_directories)):
            return db_path, state[0]
    except BlockingIOError:
        if not fast_recall:
            raise
        return _readonly_fast_index(db_path)
    except IndexUnavailable as exc:
        if fast_recall:
            _require_index_warmup()
        if not isinstance(exc.__cause__, sqlite3.DatabaseError) or not _is_corrupt(exc.__cause__):
            raise

    try:
        with _index_writer(db_path):
            conn = None
            try:
                try:
                    conn = _open_index_db(db_path, writable=True)
                    assert conn is not None
                    state = _index_state(conn, vault)
                    if state is None:
                        state = _schema_for_sync(conn, vault)
                except sqlite3.DatabaseError as exc:
                    if not _is_corrupt(exc):
                        raise
                    if fast_recall:
                        _require_index_warmup()
                    if conn is not None:
                        conn.close()
                        conn = None
                    _guard_index_path(db_path)
                    for suffix in ("-wal", "-shm", "-journal", ""):
                        db_path.with_name(db_path.name + suffix).unlink(missing_ok=True)
                    conn = _open_index_db(db_path, writable=True)
                    assert conn is not None
                    state = _schema_for_sync(conn, vault)
                fts5, existing = state
                if not _legacy_migrated(conn, base_index_path, db_path, state):
                    _write_legacy_json_tombstone(
                        base_index_path, db_path, vault, atomic_write=atomic_write_fn, now_iso=now_iso,
                    )
                    conn.execute("INSERT OR REPLACE INTO meta VALUES ('legacy_json', ?)", (str(base_index_path),))
                stale, changed = _sync_delta(existing, entries, scoped_directories)
                if stale or changed:
                    _apply_index_delta(
                        conn, entries, existing, stale, changed, fts5,
                        read_note_fn, redact_value_fn, redact_text_fn, note_title_fn, note_text_fn,
                        clean_excerpt_fn, wikilink_targets_fn,
                    )
                return db_path, fts5
            except sqlite3.DatabaseError as exc:
                raise IndexUnavailable("检索索引暂不可用") from exc
            finally:
                if conn is not None:
                    conn.close()
    except BlockingIOError:
        if not fast_recall:
            raise
        return _readonly_fast_index(db_path)


def _legacy_migrated(
    conn: sqlite3.Connection, base: Path, db_path: Path,
    state: tuple[bool, dict[str, tuple[int, int, int]]] | None,
) -> bool:
    if base.absolute() == db_path or base.suffix.lower() != ".json":
        return True
    if state is None:
        return False
    row = conn.execute("SELECT value FROM meta WHERE key='legacy_json'").fetchone()
    return row is not None and row[0] == str(base)


def _apply_index_delta(
    conn: sqlite3.Connection,
    entries: dict[str, tuple[Path, os.stat_result]],
    existing: dict[str, tuple[int, int, int]],
    stale: list[int],
    changed: list[str],
    fts5: bool,
    read_note_fn: Callable[[Path], tuple[dict[str, Any], str]],
    redact_value_fn: Callable[[Any], Any],
    redact_text_fn: Callable[[str], str],
    note_title_fn: Callable[[Path, dict[str, Any]], str],
    note_text_fn: Callable[[Path, dict[str, Any], str], str],
    clean_excerpt_fn: Callable[[str, int], str],
    wikilink_targets_fn: Callable[[str], list[str]],
) -> None:
    updates = []
    fts_updates = []
    for relative in changed:
        path, info = entries[relative]
        try:
            metadata, body = read_note_fn(path)
        except (OSError, ValueError, UnicodeError):
            if relative in existing:
                stale.append(existing[relative][0])
            continue
        clean_meta = redact_value_fn(metadata) if isinstance(metadata, dict) else {}
        if not isinstance(clean_meta, dict):
            clean_meta = {}
        clean_body = redact_text_fn(body)
        title = note_title_fn(path, clean_meta)
        project = str(clean_meta.get("project") or "")
        project_path = str(clean_meta.get("project_path") or clean_meta.get("project_key") or "").strip()
        resolved_pp = ""
        if project_path:
            try:
                resolved_pp = str(Path(project_path).expanduser().resolve())
            except (OSError, RuntimeError):
                resolved_pp = ""
        scope = str(clean_meta.get("scope") or "").strip().casefold()
        note_type = normalize_type_token(clean_meta.get("type"))
        memory_type = normalize_type_token(clean_meta.get("memory_type"))
        status = str(clean_meta.get("status") or "active")
        valid_to = str(clean_meta.get("valid_to") or "")
        source = str(clean_meta.get("source") or "")
        managed_by = str(clean_meta.get("managed_by") or "")
        tags = str(clean_meta.get("tags") or "")
        excerpt = clean_excerpt_fn(clean_body, SEARCH_EXCERPT_CHARS)
        haystack = note_text_fn(path, clean_meta, clean_body)
        links = wikilink_targets_fn(clean_body)
        meta_json = json.dumps(clean_meta, ensure_ascii=False, separators=(",", ":"))
        links_json = json.dumps(links, ensure_ascii=False, separators=(",", ":"))
        updates.append((
            relative, info.st_mtime_ns, info.st_size, info.st_mtime, title, project, resolved_pp, scope,
            clean_meta.get("context_role") == "project-overview" or clean_meta.get("project_overview") is True,
            is_user_overview(clean_meta),
            (project.strip() or (Path(project_path).name if project_path else "")).casefold(),
            note_type, memory_type, status, valid_to, is_model_extracted(clean_meta), source, managed_by, tags, excerpt,
            meta_json, links_json, haystack,
        ))
        if fts5:
            fts_updates.append((relative, extract_index_tokens(f"{title} {project} {tags}"),
                                extract_index_tokens(clean_body)))

    conn.execute("BEGIN IMMEDIATE")
    try:
        affected = [(note_id,) for note_id in stale]
        affected.extend((existing[row[0]][0],) for row in updates if row[0] in existing)
        conn.executemany("DELETE FROM note_aliases WHERE note_id=?", affected)
        if fts5:
            conn.executemany("DELETE FROM notes_fts WHERE rowid=?", affected)
        conn.executemany("DELETE FROM notes WHERE id=?", [(note_id,) for note_id in stale])
        conn.executemany(
            """INSERT INTO notes (
                relative, mtime_ns, size, modified, title, project, project_path, scope, overview, user_overview,
                display_project, note_type, memory_type, status, valid_to, model_extracted, source, managed_by, tags,
                excerpt, metadata_json, wikilinks_json, haystack
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(relative) DO UPDATE SET mtime_ns=excluded.mtime_ns, size=excluded.size,
                modified=excluded.modified, title=excluded.title, project=excluded.project,
                project_path=excluded.project_path, scope=excluded.scope, overview=excluded.overview,
                user_overview=excluded.user_overview, valid_to=excluded.valid_to, model_extracted=excluded.model_extracted,
                display_project=excluded.display_project, note_type=excluded.note_type,
                memory_type=excluded.memory_type, status=excluded.status, source=excluded.source,
                managed_by=excluded.managed_by, tags=excluded.tags, excerpt=excluded.excerpt,
                metadata_json=excluded.metadata_json, wikilinks_json=excluded.wikilinks_json,
                haystack=excluded.haystack""",
            updates,
        )
        ids = {
            rel: conn.execute("SELECT id FROM notes WHERE relative=?", (rel,)).fetchone()[0]
            for rel, *_ in updates
        }
        conn.executemany(
            "INSERT INTO note_aliases (alias, note_id) VALUES (?,?)",
            ((key, ids[rel]) for rel, _, _, _, title, *_ in updates for key in _reference_keys(rel, title)),
        )
        if fts5:
            conn.executemany(
                "INSERT INTO notes_fts (rowid, relative, title_tokens, body_tokens) VALUES (?,?,?,?)",
                ((ids[rel], rel, title, body) for rel, title, body in fts_updates),
            )
        conn.commit()
    except BaseException:
        conn.rollback()
        raise


@contextmanager
def _read_index(db_path: Path) -> Iterator[sqlite3.Connection | None]:
    conn = None
    fd = None
    try:
        _guard_index_path(db_path)
        lock_path = db_path.with_name(db_path.name + ".lock")
        try:
            fd = os.open(lock_path, os.O_RDONLY | os.O_NOFOLLOW)
        except FileNotFoundError:
            pass  # First open or an index written by the previous version.
        if fd is not None:
            try:
                fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                if os.environ.get("AKB_HOOK_FAST_RECALL") != "1":
                    raise
                # A hook reads an already published index; a held writer lock must
                # not turn a readable read-only snapshot into a warmup request.
                os.close(fd)
                fd = None
        conn = _open_index_db(db_path, writable=False)
        yield conn
    except sqlite3.DatabaseError as exc:
        raise IndexUnavailable("检索索引暂不可读") from exc
    finally:
        if conn is not None:
            conn.close()
        if fd is not None:
            os.close(fd)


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


def _candidate_filters(
    directories: Iterable[str] | None,
    project_lower: str,
    resolved_project_path: str | None,
    memory_type: str,
    include_inactive: bool,
    include_sessions: bool,
    has_query: bool,
    user_overview_only: bool,
    has_feedback: bool,
) -> tuple[str, list[Any]]:
    clauses: list[str] = []
    params: list[Any] = []
    dirs = [_directory_prefix(d) for d in directories or ()]
    if dirs and "." not in dirs:
        dir_clauses: list[str] = []
        for directory in dirs:
            escaped = directory.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            # LIKE is ASCII case-insensitive; the literal prefix guard matches the scan.
            dir_clauses.append("(n.relative = ? OR (n.relative LIKE ? ESCAPE '\\' AND instr(n.relative, ?) = 1))")
            params.extend([directory, escaped + "/%", directory + "/"])
        clauses.append(f"({' OR '.join(dir_clauses)})")

    if not include_inactive:
        clauses.append("n.status NOT IN ('superseded', 'revoked', 'conflict', 'ignored', 'pending')")
        clauses.append("(n.valid_to = '' OR NOT akb_expired(n.valid_to))")
        if has_feedback:
            clauses.append("(NOT n.model_extracted OR akb_feedback(n.relative) >= 0)")
    requested = normalize_type_token(memory_type)
    if requested in CANONICAL_FIXTURE_TYPES:
        clauses.append("(n.note_type = ? OR n.memory_type = ?)")
        params.extend([requested, requested])
    else:
        clauses.append("n.note_type NOT IN ('validation', 'test-fixture')")
        clauses.append("n.memory_type NOT IN ('validation', 'test-fixture')")
        if requested:
            clauses.append("coalesce(nullif(n.memory_type, ''), n.note_type) = ?")
            params.append(requested)
    if not include_sessions:
        clauses.append("n.note_type != 'session-evidence'")
    if user_overview_only:
        clauses.append("n.user_overview = 1")
    elif resolved_project_path is not None:
        if has_query:
            clauses.append(
                "(n.project_path = ? OR (n.scope = 'user' AND n.display_project = '' AND n.project_path = ''))"
            )
        else:
            clauses.append("(n.project_path = ? AND n.scope != 'user')")
        params.append(resolved_project_path)
    elif project_lower:
        if has_query:
            clauses.append(
                "(n.display_project = ? OR (n.scope != 'project' AND n.display_project = '' AND n.project_path = ''))"
            )
        else:
            clauses.append("(n.display_project = ? AND n.scope != 'user')")
        params.append(project_lower.casefold())
    return " AND ".join(clauses) or "1=1", params


def _effective_candidate_limit(candidate_limit: int | None) -> int:
    if candidate_limit is not None:
        return max(1, int(candidate_limit))
    raw = os.environ.get("AKB_SEARCH_CANDIDATE_LIMIT", "").strip()
    if raw:
        try:
            return max(1, int(raw))
        except ValueError:
            pass
    return DEFAULT_CANDIDATE_LIMIT


def _embedded_latin_terms(parsed_query: dict[str, Any]) -> list[str]:
    # unicode61 only matches tokens/prefixes. Supply embedded Latin terms (such
    # as needle in xneedle) to the same scorer, without rehydrating FTS matches.
    terms = list(dict.fromkeys([
        *parsed_query["latin_exact"], *(t for t in parsed_query["latin_subwords"] if len(t) >= 2),
    ]))[:96]
    if parsed_query["cjk_spans"]:
        # In mixed queries, tiny embedded fragments (one in exponential)
        # can drown out relevant CJK matches. FTS still handles short tokens.
        terms = [term for term in terms if len(term) >= 4]
    return terms


def _text_candidate_batches(
    conn: sqlite3.Connection,
    fts5: bool,
    parsed_query: dict[str, Any],
    filter_sql: str,
    params: list[Any],
    candidate_limit: int,
    max_batches: int = MAX_CANDIDATE_BATCHES,
) -> Iterator[list[tuple[Any, ...]]]:
    fields = "n.id, n.relative, n.modified, n.title, n.project, n.overview, n.haystack, n.model_extracted"
    if not fts5:
        yield conn.execute(f"SELECT {fields} FROM notes n WHERE {filter_sql}", params).fetchall()
        return

    match_expr = _fts_match_expression(parsed_query)
    terms = _embedded_latin_terms(parsed_query)
    fts_active = bool(match_expr)
    infix_active = bool(terms)
    if not fts_active and not infix_active:
        return

    body_match = " OR ".join("instr(n.haystack, ?) > 0" for _ in terms)
    title_match = " OR ".join("instr(lower(n.title), ?) > 0" for _ in terms)
    not_in_fts = "AND n.id NOT IN (SELECT rowid FROM notes_fts WHERE notes_fts MATCH ?)" if match_expr else ""

    for batch_idx in range(max(1, max_batches)):
        if not fts_active and not infix_active:
            break
        offset = batch_idx * candidate_limit
        batch_rows: list[tuple[Any, ...]] = []
        if fts_active:
            fts_rows = conn.execute(
                f"""SELECT {fields} FROM notes_fts JOIN notes n ON n.id = notes_fts.rowid
                    WHERE notes_fts MATCH ? AND {filter_sql}
                    ORDER BY bm25(notes_fts, 0.0, 4.0, 1.0), n.modified DESC, n.relative
                    LIMIT ? OFFSET ?""",
                [match_expr, *params, candidate_limit, offset],
            ).fetchall()
            batch_rows.extend(fts_rows)
            if len(fts_rows) < candidate_limit:
                fts_active = False
        if infix_active:
            infix_rows = conn.execute(
                f"""SELECT {fields} FROM notes n
                    WHERE {filter_sql} AND ({body_match}) {not_in_fts}
                    ORDER BY ({title_match}) DESC, n.modified DESC, n.relative
                    LIMIT ? OFFSET ?""",
                [*params, *terms, *([match_expr] if match_expr else []), *terms, candidate_limit, offset],
            ).fetchall()
            batch_rows.extend(infix_rows)
            if len(infix_rows) < candidate_limit:
                infix_active = False
        if batch_rows:
            yield batch_rows


def _text_candidates(
    conn: sqlite3.Connection,
    fts5: bool,
    parsed_query: dict[str, Any],
    filter_sql: str,
    params: list[Any],
    candidate_limit: int,
) -> Iterator[tuple[Any, ...]]:
    for batch_rows in _text_candidate_batches(
        conn, fts5, parsed_query, filter_sql, params, candidate_limit, max_batches=1,
    ):
        yield from batch_rows


def _rank_candidate_batches(
    conn: sqlite3.Connection,
    fts5: bool,
    parsed_query: dict[str, Any],
    prefixes: tuple[str, str, str, str],
    project_lower: str,
    filter_sql: str,
    params: list[Any],
    candidate_limit: int,
    page_size: int,
    max_batches: int = MAX_CANDIDATE_BATCHES,
    feedback_scores: dict[str, int] | None = None,
) -> Iterator[list[tuple[int, int]]]:
    if parsed_query["raw"]:
        seen_ids: set[int] = set()
        for batch_rows in _text_candidate_batches(
            conn, fts5, parsed_query, filter_sql, params, candidate_limit, max_batches=max_batches,
        ):
            ranked = []
            for note_id, relative, modified, title, project, overview, haystack, model_extracted in batch_rows:
                if note_id in seen_ids:
                    continue
                seen_ids.add(note_id)
                score = score_note_record(
                    title_lower=title.lower(), haystack_lower=haystack, relative=relative,
                    metadata={"project": project, "project_overview": bool(overview)},
                    parsed_query=parsed_query, project_lower=project_lower, prefixes=prefixes,
                )
                if score > 0:
                    delta = (feedback_scores or {}).get(relative, 0)
                    score += max(0, delta) if model_extracted else delta
                    ranked.append((score, modified, relative, note_id))
            if ranked:
                ranked.sort(key=lambda row: (-row[0], -row[1], row[2]))
                yield [(note_id, score) for score, _, _, note_id in ranked]
        return

    # Empty queries need only metadata. Page in final rank order so publication
    # checks can reject any number of stale rows without losing valid results.
    conn.create_function("akb_lower", 1, str.lower, deterministic=True)
    feedback_sql = ""
    if feedback_scores:
        feedback_sql = """+ CASE WHEN n.model_extracted THEN max(akb_feedback(n.relative), 0)
                                  ELSE akb_feedback(n.relative) END"""
    for offset in range(0, 2**63 - 1, page_size):
        batch = conn.execute(
            f"""SELECT n.id, 1 +
                    CASE WHEN instr(n.relative, ?) = 1 THEN 10
                         WHEN instr(n.relative, ?) = 1 THEN 8
                         WHEN instr(n.relative, ?) = 1 THEN 7
                         WHEN instr(n.relative, ?) = 1 THEN -1 ELSE 0 END +
                    CASE WHEN ? != '' AND akb_lower(trim(n.project)) = ? THEN 8 ELSE 0 END +
                    CASE WHEN ? != '' AND n.overview THEN 4 ELSE 0 END {feedback_sql} AS score
                FROM notes n WHERE {filter_sql}
                ORDER BY score DESC, n.modified DESC, n.relative
                LIMIT ? OFFSET ?""",
            [*prefixes, project_lower, project_lower, project_lower, *params, page_size, offset],
        ).fetchall()
        if batch:
            yield batch
        if len(batch) < page_size:
            break


def _rank_candidate_ids(
    conn: sqlite3.Connection,
    fts5: bool,
    parsed_query: dict[str, Any],
    prefixes: tuple[str, str, str, str],
    project_lower: str,
    filter_sql: str,
    params: list[Any],
    candidate_limit: int,
    page_size: int,
    max_batches: int = MAX_CANDIDATE_BATCHES,
) -> Iterator[tuple[int, int]]:
    for batch in _rank_candidate_batches(
        conn, fts5, parsed_query, prefixes, project_lower,
        filter_sql, params, candidate_limit, page_size, max_batches=max_batches,
    ):
        yield from batch


def _hydrate_ranked_batch(
    conn: sqlite3.Connection,
    ranked_batch: list[tuple[int, int]],
    page_size: int,
) -> Iterator[dict[str, Any]]:
    batch_iter = iter(ranked_batch)
    while batch := list(islice(batch_iter, max(1, page_size))):
        placeholders = ",".join("?" for _ in batch)
        rows = {
            note_id: (rel, modified, title, excerpt, meta_json)
            for note_id, rel, modified, title, excerpt, meta_json in conn.execute(
                f"""SELECT id, relative, modified, title, excerpt, metadata_json
                    FROM notes WHERE id IN ({placeholders})""",
                [note_id for note_id, _ in batch],
            )
        }
        for note_id, score in batch:
            rel, modified, title, excerpt, meta_json = rows[note_id]
            metadata = json.loads(meta_json)
            if not isinstance(metadata, dict):
                raise IndexUnavailable("检索索引的笔记元数据无效")
            yield {
                "relative": rel, "modified": modified, "title": title,
                "excerpt": excerpt, "metadata": metadata, "score": score,
            }


def query_candidate_batches(
    db_path: Path,
    fts5: bool,
    *,
    parsed_query: dict[str, Any],
    prefixes: tuple[str, str, str, str],
    directories: Iterable[str] | None = None,
    project_lower: str = "",
    resolved_project_path: str | None = None,
    memory_type: str = "",
    include_inactive: bool = False,
    include_sessions: bool = False,
    candidate_limit: int | None = None,
    max_batches: int = MAX_CANDIDATE_BATCHES,
    page_size: int = 8,
    vault: Path | None = None,
    now: dt.datetime | None = None,
    user_overview_only: bool = False,
    feedback_scores: dict[str, int] | None = None,
) -> Iterator[Iterator[dict[str, Any]]]:
    """Yield per-batch candidate iterators while keeping the read connection open."""
    effective_limit = _effective_candidate_limit(candidate_limit)
    has_query = bool(parsed_query["raw"])
    with _read_index(db_path) as conn:
        _verify_owner(conn, vault)
        assert conn is not None
        conn.create_function("akb_casefold", 1, str.casefold, deterministic=True)
        as_of = now if now is not None else dt.datetime.now().astimezone()
        conn.create_function("akb_expired", 1, lambda value: note_is_expired(value, as_of), deterministic=True)
        if feedback_scores:
            conn.create_function("akb_feedback", 1, lambda relative: feedback_scores.get(relative, 0), deterministic=True)
        filter_sql, params = _candidate_filters(
            directories, project_lower, resolved_project_path, memory_type,
            include_inactive, include_sessions, has_query, user_overview_only, bool(feedback_scores),
        )
        for batch_idx, ranked_batch in enumerate(_rank_candidate_batches(
            conn, fts5, parsed_query, prefixes, project_lower,
            filter_sql, params, effective_limit, page_size, max_batches=max_batches,
            feedback_scores=feedback_scores,
        )):
            hydrate_page = max(page_size, 64) if (has_query and batch_idx >= 1) else page_size
            yield _hydrate_ranked_batch(conn, ranked_batch, hydrate_page)


def query_candidates(
    db_path: Path,
    fts5: bool,
    *,
    parsed_query: dict[str, Any],
    prefixes: tuple[str, str, str, str],
    directories: Iterable[str] | None = None,
    project_lower: str = "",
    resolved_project_path: str | None = None,
    memory_type: str = "",
    include_inactive: bool = False,
    include_sessions: bool = False,
    candidate_limit: int | None = None,
    max_batches: int = MAX_CANDIDATE_BATCHES,
    page_size: int = 8,
    vault: Path | None = None,
    feedback_scores: dict[str, int] | None = None,
) -> Iterator[dict[str, Any]]:
    """Rank lightweight rows, loading excerpts and full metadata only in result pages."""
    with closing(query_candidate_batches(
        db_path, fts5,
        parsed_query=parsed_query, prefixes=prefixes, directories=directories,
        project_lower=project_lower, resolved_project_path=resolved_project_path,
        memory_type=memory_type, include_inactive=include_inactive,
        include_sessions=include_sessions, candidate_limit=candidate_limit,
        max_batches=max_batches, page_size=page_size, vault=vault,
        feedback_scores=feedback_scores,
    )) as batches:
        for batch in batches:
            yield from batch


def _verify_owner(conn: sqlite3.Connection | None, vault: Path | None) -> None:
    if conn is None:
        raise IndexUnavailable("检索索引不存在")
    conn.execute("BEGIN")
    if vault is not None and conn.execute("SELECT value FROM meta WHERE key='vault'").fetchone() != (str(vault),):
        raise IndexUnavailable("检索索引的 Vault 已变化")


def lookup_reference_candidates(db_path: Path, reference_key: str, *, vault: Path | None = None) -> list[str]:
    """Look up normalized relative paths, filenames, stems, or titles."""
    with _read_index(db_path) as conn:
        _verify_owner(conn, vault)
        assert conn is not None
        key = reference_key.replace("\\", "/").strip("/").casefold()
        return [rel for (rel,) in conn.execute(
            """SELECT DISTINCT n.relative FROM note_aliases a JOIN notes n ON n.id = a.note_id
               WHERE a.alias IN (?, ?) ORDER BY n.relative""",
            (key, key if key.endswith(".md") else f"{key}.md"),
        )]


def load_link_graph_rows(
    db_path: Path, *, vault: Path | None = None, summaries: bool = True,
) -> dict[str, dict[str, Any]]:
    """Load cached title, metadata summary, and wikilinks for all indexed notes."""
    with _read_index(db_path) as conn:
        _verify_owner(conn, vault)
        assert conn is not None
        graph: dict[str, dict[str, Any]] = {}
        fields = "relative, title, wikilinks_json" + (", metadata_json, excerpt" if summaries else "")
        for rel, title, links_json, *summary in conn.execute(f"SELECT {fields} FROM notes"):
            links = json.loads(links_json)
            graph[rel] = {"title": title, "wikilinks": links if isinstance(links, list) else []}
            if summary:
                metadata = json.loads(summary[0])
                graph[rel].update(metadata=metadata if isinstance(metadata, dict) else {}, excerpt=summary[1])
        return graph


def load_note_summaries(
    db_path: Path, relatives: list[str], *, vault: Path,
) -> dict[str, dict[str, Any]]:
    """Fetch metadata and excerpts only for graph nodes returned to the caller."""
    with _read_index(db_path) as conn:
        _verify_owner(conn, vault)
        assert conn is not None
        placeholders = ",".join("?" for _ in relatives)
        return {
            rel: {"title": title, "excerpt": excerpt, "metadata": json.loads(meta_json)}
            for rel, title, excerpt, meta_json in conn.execute(
                f"SELECT relative, title, excerpt, metadata_json FROM notes WHERE relative IN ({placeholders})",
                relatives,
            )
        }
