from __future__ import annotations

import fnmatch
import hashlib
import os
import stat
import tempfile
import re
import sqlite3
from dataclasses import dataclass, asdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

from .config import (
    ConfigError,
    load_json,
    load_limits,
    normalize_project,
    project_index_candidates,
    project_index_policy,
    project_memory_dir,
    project_root,
)
from .locks import project_writer_lock
from .security import (
    has_excluded_segment,
    is_sensitive_name,
    is_supported_text,
    looks_binary,
    redact_secrets,
)


@dataclass
class IndexStats:
    project: str
    fts_mode: str
    candidate_files: int = 0
    indexed_files: int = 0
    indexed_chunks: int = 0
    indexed_chars: int = 0
    skipped_missing: int = 0
    skipped_unsafe: int = 0
    skipped_sensitive: int = 0
    skipped_binary: int = 0
    skipped_too_large: int = 0
    skipped_unsupported: int = 0
    redactions: int = 0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def index_db_path(project: str) -> Path:
    return project_memory_dir(project) / "index.sqlite"


def _detect_fts5(connection: sqlite3.Connection) -> bool:
    try:
        connection.execute("CREATE VIRTUAL TABLE temp.__fts5_test USING fts5(x)")
        connection.execute("DROP TABLE temp.__fts5_test")
        return True
    except sqlite3.OperationalError:
        return False


def _create_schema(connection: sqlite3.Connection, fts_mode: str) -> None:
    connection.executescript(
        """
        PRAGMA journal_mode=DELETE;
        PRAGMA synchronous=FULL;
        CREATE TABLE metadata (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        );
        CREATE TABLE documents (
            relative_path TEXT NOT NULL,
            source_type TEXT NOT NULL,
            size_bytes INTEGER NOT NULL,
            mtime_ns INTEGER NOT NULL,
            sha256 TEXT NOT NULL,
            chunk_count INTEGER NOT NULL,
            redaction_count INTEGER NOT NULL,
            PRIMARY KEY (relative_path, source_type)
        );
        """
    )
    if fts_mode == "fts5":
        connection.execute(
            """
            CREATE VIRTUAL TABLE chunks_fts USING fts5(
                relative_path UNINDEXED,
                source_type UNINDEXED,
                start_line UNINDEXED,
                end_line UNINDEXED,
                text,
                tokenize='unicode61'
            )
            """
        )
    else:
        connection.executescript(
            """
            CREATE TABLE chunks_plain (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                relative_path TEXT NOT NULL,
                source_type TEXT NOT NULL,
                start_line INTEGER NOT NULL,
                end_line INTEGER NOT NULL,
                text TEXT NOT NULL
            );
            CREATE INDEX idx_chunks_plain_path
                ON chunks_plain(relative_path, source_type);
            """
        )
    connection.execute(
        "INSERT INTO metadata(key, value) VALUES('fts_mode', ?)",
        (fts_mode,),
    )
    connection.commit()


def _read_text(path: Path) -> tuple[str | None, bool]:
    data = path.read_bytes()
    if looks_binary(data):
        return None, True
    for encoding in ("utf-8-sig", "utf-8", "cp1252"):
        try:
            return data.decode(encoding), False
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", errors="replace"), False


def _chunk_text(
    text: str,
    *,
    max_chars: int = 3000,
    overlap_chars: int = 250,
) -> list[tuple[int, int, str]]:
    lines = text.splitlines()
    if not lines:
        return []

    chunks: list[tuple[int, int, str]] = []
    start = 0
    while start < len(lines):
        current: list[str] = []
        length = 0
        end = start

        while end < len(lines):
            line = lines[end]
            addition = len(line) + (1 if current else 0)
            if current and length + addition > max_chars:
                break
            if not current and len(line) > max_chars:
                current.append(line[:max_chars])
                end += 1
                break
            current.append(line)
            length += addition
            end += 1

        if not current:
            break

        chunk_text = "\n".join(current).strip()
        if chunk_text:
            chunks.append((start + 1, end, chunk_text))

        if end >= len(lines):
            break

        overlap = 0
        next_start = end
        while next_start > start:
            candidate = lines[next_start - 1]
            if overlap + len(candidate) + 1 > overlap_chars:
                break
            overlap += len(candidate) + 1
            next_start -= 1

        if next_start <= start:
            next_start = end
        start = next_start

    return chunks


def _normalise_relative(path: Path) -> str:
    return path.as_posix()


def _matches_any(value: str, patterns: Iterable[str]) -> bool:
    normalised = value.replace("\\", "/").lower()
    name = Path(normalised).name
    for pattern in patterns:
        candidate = str(pattern).replace("\\", "/").lower()
        variants = [candidate]
        while variants[-1].startswith("**/"):
            variants.append(variants[-1][3:])
        if any(fnmatch.fnmatch(normalised, item) or fnmatch.fnmatch(name, item) for item in variants):
            return True
    return False


def _load_policy(project: str) -> dict[str, Any]:
    path = project_index_policy(project)
    if path and path.exists():
        return load_json(path)
    limits = load_limits()
    return {
        "max_file_bytes": int(limits.get("max_index_file_bytes", 2 * 1024 * 1024)),
        "include_patterns": ["*.md", "*.txt", "*.py", "*.ps1", "*.sql", "*.json"],
        "exclude_directory_patterns": [],
        "exclude_file_patterns": [],
    }


def _has_link_component(root: Path, path: Path) -> bool:
    try:
        relative = path.relative_to(root)
        cursor = root
        for part in relative.parts:
            cursor = cursor / part
            info = cursor.lstat()
            if stat.S_ISLNK(info.st_mode) or (
                getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
            ):
                return True
    except (ValueError, OSError):
        return True
    return False


def _path_rejection(root: Path, path: Path, policy: dict[str, Any], *, directory: bool = False) -> str | None:
    # Check the original spelling before resolve: a link to an allowed target is
    # still a link and must not bypass exclusions or traverse another location.
    root = root.resolve()
    path = Path(os.path.abspath(path))
    try:
        relative = path.relative_to(root)
        path.resolve().relative_to(root)
    except (ValueError, OSError, RuntimeError):
        return "unsafe"
    if not path.exists():
        return "missing"
    if _has_link_component(root, path):
        return "unsafe"
    if is_sensitive_name(path):
        return "sensitive"
    if has_excluded_segment(relative, {".ai-control", "raw", "meetings"}):
        return "unsafe"
    directories = relative.parts if directory else relative.parts[:-1]
    directory_patterns = policy.get("exclude_directory_patterns", [])
    for end in range(1, len(directories) + 1):
        prefix = "/".join(directories[:end])
        if any(_matches_any(value, directory_patterns) for value in (prefix, prefix + "/", prefix + "/_")):
            return "unsafe"
    if directory:
        return None
    if not path.is_file():
        return "unsafe"
    value = relative.as_posix()
    if _matches_any(value, policy.get("exclude_file_patterns", [])):
        return "unsafe"
    include = policy.get("include_patterns", [])
    if include and not _matches_any(value, include):
        return "unsupported"
    return None


def _walk_files(root: Path, policy: dict[str, Any]) -> Iterable[Path]:
    for folder, directories, filenames in os.walk(root, followlinks=False):
        parent = Path(folder)
        directories[:] = [name for name in directories
                          if _path_rejection(root, parent / name, policy, directory=True) is None]
        for name in filenames:
            yield parent / name


def _candidate_paths(project: str, policy: dict[str, Any], stats: IndexStats | None = None) -> list[Path]:
    root = project_root(project)
    candidate_file = project_index_candidates(project)
    if candidate_file and candidate_file.exists():
        paths = []
        for raw in candidate_file.read_text(encoding="utf-8-sig", errors="replace").splitlines():
            value = raw.strip()
            if value:
                candidate = Path(value.replace("\\", os.sep))
                paths.append(candidate if candidate.is_absolute() else root / candidate)
    else:
        paths = _walk_files(root, policy)
    candidates: list[Path] = []
    for path in paths:
        reason = _path_rejection(root, path, policy)
        if reason:
            if stats is not None:
                field = "skipped_" + reason
                setattr(stats, field, getattr(stats, field) + 1)
            continue
        candidates.append(Path(os.path.abspath(path)))
    return sorted(set(candidates))


def _memory_files(project: str) -> list[Path]:
    memory = project_memory_dir(project)
    names = {"BRIEF.md", "NOW.md", "TASKS.md", "DECISIONS.md", "GLOSSARY.md", "MEETING_STATE.md", "HANDOFF.md"}
    policy = {"include_patterns": ["*.md"]}
    files = [memory / name for name in names]
    for folder_name in ("runbooks", "legacy-import"):
        folder = memory / folder_name
        if folder.exists() and _path_rejection(memory, folder, policy, directory=True) is None:
            files.extend(_walk_files(folder, policy))
    return sorted(set(path for path in files if _path_rejection(memory, path, policy) is None))


def _insert_file(
    connection: sqlite3.Connection,
    *,
    path: Path,
    display_path: str,
    source_type: str,
    fts_mode: str,
    stats: IndexStats,
    max_file_bytes: int,
) -> None:
    if not path.exists():
        stats.skipped_missing += 1
        return
    if is_sensitive_name(path):
        stats.skipped_sensitive += 1
        return
    if path.stat().st_size > max_file_bytes:
        stats.skipped_too_large += 1
        return
    if not is_supported_text(path):
        stats.skipped_unsupported += 1
        return

    text, binary = _read_text(path)
    if binary or text is None:
        stats.skipped_binary += 1
        return

    text, redaction_count = redact_secrets(text)
    chunks = _chunk_text(text)
    if not chunks:
        return

    digest = hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()
    stat = path.stat()

    connection.execute(
        """
        INSERT OR REPLACE INTO documents(
            relative_path, source_type, size_bytes, mtime_ns,
            sha256, chunk_count, redaction_count
        ) VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (
            display_path,
            source_type,
            stat.st_size,
            stat.st_mtime_ns,
            digest,
            len(chunks),
            redaction_count,
        ),
    )

    for start_line, end_line, chunk in chunks:
        if fts_mode == "fts5":
            connection.execute(
                """
                INSERT INTO chunks_fts(
                    relative_path, source_type, start_line, end_line, text
                ) VALUES (?, ?, ?, ?, ?)
                """,
                (display_path, source_type, start_line, end_line, chunk),
            )
        else:
            connection.execute(
                """
                INSERT INTO chunks_plain(
                    relative_path, source_type, start_line, end_line, text
                ) VALUES (?, ?, ?, ?, ?)
                """,
                (display_path, source_type, start_line, end_line, chunk),
            )

    stats.indexed_files += 1
    stats.indexed_chunks += len(chunks)
    stats.indexed_chars += len(text)
    stats.redactions += redaction_count


def rebuild_index(project: str) -> dict[str, Any]:
    project_id = normalize_project(project)
    root = project_root(project_id)
    memory = project_memory_dir(project_id)
    policy = _load_policy(project_id)
    max_file_bytes = int(policy.get("max_file_bytes", 2 * 1024 * 1024))
    memory.mkdir(parents=True, exist_ok=True)
    database = index_db_path(project_id)
    stats = IndexStats(project=project_id, fts_mode="unknown")
    with project_writer_lock(project_id, wait_seconds=15):
        from .memory import _read_state, _recover_promotion_unlocked
        _recover_promotion_unlocked(memory)
        candidates = _candidate_paths(project_id, policy, stats)
        stats.candidate_files = len(candidates)
        descriptor, filename = tempfile.mkstemp(prefix=".index-", suffix=".sqlite", dir=memory)
        os.close(descriptor)
        temp_database = Path(filename)
        try:
            connection = sqlite3.connect(temp_database)
            try:
                fts_mode = "fts5" if _detect_fts5(connection) else "plain"
                stats.fts_mode = fts_mode
                _create_schema(connection, fts_mode)
                for source_type, paths, base, path_policy in (
                    ("project", candidates, root, policy),
                    ("memory", _memory_files(project_id), memory, {"include_patterns": ["*.md"]}),
                ):
                    for path in paths:
                        reason = _path_rejection(base, path, path_policy)
                        if reason:
                            field = "skipped_" + reason
                            setattr(stats, field, getattr(stats, field) + 1)
                            continue
                        relative = _normalise_relative(path.relative_to(base))
                        _insert_file(connection, path=path,
                                     display_path=("memory://" if source_type == "memory" else "") + relative,
                                     source_type=source_type, fts_mode=fts_mode, stats=stats,
                                     max_file_bytes=max_file_bytes)
                for key, value in {
                    "project": project_id, "root": str(root),
                    "candidate_files": str(stats.candidate_files), "indexed_files": str(stats.indexed_files),
                    "indexed_chunks": str(stats.indexed_chunks), "redactions": str(stats.redactions),
                    "memory_revision": str(_read_state(memory)["revision"]),
                }.items():
                    connection.execute("INSERT OR REPLACE INTO metadata(key, value) VALUES(?, ?)", (key, value))
                connection.commit()
                if connection.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                    raise ConfigError("New index failed SQLite integrity validation")
            finally:
                connection.close()
            # Windows can reject replacement while a reader holds the old file;
            # in that case the old valid index stays in place and the caller retries.
            temp_database.replace(database)
        finally:
            for suffix in ("", "-wal", "-shm", "-journal"):
                Path(str(temp_database) + suffix).unlink(missing_ok=True)
    return stats.to_dict()


def refresh_memory_index(project: str) -> dict[str, Any]:
    project_id = normalize_project(project)
    database = index_db_path(project_id)
    if not database.exists():
        return {"updated": False, "reason": "index_missing"}

    policy = _load_policy(project_id)
    max_file_bytes = int(policy.get("max_file_bytes", 2 * 1024 * 1024))
    memory = project_memory_dir(project_id)
    stats = IndexStats(project=project_id, fts_mode="unknown")

    with project_writer_lock(project_id, wait_seconds=15):
        from .memory import _read_state, _recover_promotion_unlocked
        _recover_promotion_unlocked(memory)
        connection = sqlite3.connect(database)
        try:
            row = connection.execute(
                "SELECT value FROM metadata WHERE key='fts_mode'"
            ).fetchone()
            fts_mode = row[0] if row else "plain"
            stats.fts_mode = fts_mode

            connection.execute("DELETE FROM documents WHERE source_type='memory'")
            if fts_mode == "fts5":
                connection.execute("DELETE FROM chunks_fts WHERE source_type='memory'")
            else:
                connection.execute(
                    "DELETE FROM chunks_plain WHERE source_type='memory'"
                )

            for path in _memory_files(project_id):
                relative = path.relative_to(memory)
                _insert_file(
                    connection,
                    path=path,
                    display_path=f"memory://{_normalise_relative(relative)}",
                    source_type="memory",
                    fts_mode=fts_mode,
                    stats=stats,
                    max_file_bytes=max_file_bytes,
                )
            connection.execute(
                "INSERT OR REPLACE INTO metadata(key, value) VALUES('memory_revision', ?)",
                (str(_read_state(memory)["revision"]),),
            )
            connection.commit()
        finally:
            connection.close()

    result = stats.to_dict()
    result["updated"] = True
    return result


_SEARCH_STOPWORDS = {
    "a", "an", "and", "are", "as", "at", "be", "by", "de", "del",
    "el", "en", "for", "from", "in", "is", "la", "las", "los", "of",
    "on", "or", "para", "the", "this", "to", "un", "una", "with", "y",
}

_CURRENT_INTENT_TERMS = {
    "active", "actual", "ahora", "current", "latest", "newest", "now",
    "today", "ultimo", "último", "recent", "reciente",
}


def _query_terms(query: str) -> list[str]:
    values = re.findall(r"[\w.-]{2,}", query, flags=re.UNICODE)
    unique: list[str] = []
    seen: set[str] = set()
    for value in values:
        value = value.strip(".-")
        normalized = value.lower()
        if not value or normalized in _SEARCH_STOPWORDS or normalized in seen:
            continue
        unique.append(value)
        seen.add(normalized)
        if len(unique) >= 12:
            break
    return unique


def _query_has_current_intent(terms: list[str]) -> bool:
    return any(term.lower() in _CURRENT_INTENT_TERMS for term in terms)


def _path_date(value: str) -> datetime | None:
    candidates = re.findall(
        r"(?<!\d)(20\d{2})[-_]?([01]\d)[-_]?([0-3]\d)(?!\d)",
        value,
    )
    parsed: list[datetime] = []
    for year, month, day in candidates:
        try:
            parsed.append(
                datetime(
                    int(year),
                    int(month),
                    int(day),
                    tzinfo=timezone.utc,
                )
            )
        except ValueError:
            continue
    return max(parsed) if parsed else None


def _freshness_date(
    relative_path: str,
    mtime_ns: int | None,
) -> tuple[datetime | None, str]:
    path_value = _path_date(relative_path)
    mtime_value: datetime | None = None
    if mtime_ns:
        try:
            mtime_value = datetime.fromtimestamp(
                int(mtime_ns) / 1_000_000_000,
                tz=timezone.utc,
            )
        except (OSError, OverflowError, ValueError):
            mtime_value = None

    if path_value:
        return path_value, "path"
    if mtime_value:
        return mtime_value, "mtime"
    return None, "unknown"


def _memory_priority(relative_path: str, source_type: str) -> float:
    if source_type != "memory":
        return 0.0

    lower = relative_path.lower()
    priorities = (
        ("memory://now.md", 120.0),
        ("memory://handoff.md", 112.0),
        ("memory://meeting_state.md", 104.0),
        ("memory://tasks.md", 96.0),
        ("memory://decisions.md", 92.0),
        ("memory://brief.md", 78.0),
        ("legacy-import/projects/therealreal/state.md", 72.0),
        ("legacy-import/handoffs/", 68.0),
        ("legacy-import/", 50.0),
    )
    for marker, score in priorities:
        if marker in lower:
            return score
    return 45.0


def _freshness_score(
    value: datetime | None,
    *,
    current_intent: bool,
) -> float:
    if value is None:
        return -5.0 if current_intent else 0.0

    now = datetime.now(timezone.utc)
    age_days = max(0.0, (now - value).total_seconds() / 86400.0)

    if current_intent:
        if age_days <= 7:
            return 70.0
        if age_days <= 30:
            return 50.0
        if age_days <= 90:
            return 20.0
        if age_days <= 180:
            return 0.0
        return -30.0

    if age_days <= 30:
        return 15.0
    if age_days <= 90:
        return 8.0
    if age_days <= 365:
        return 0.0
    return -5.0


def _score_candidate(
    *,
    relative_path: str,
    source_type: str,
    text: str,
    terms: list[str],
    query: str,
    mtime_ns: int | None,
    fts_rank: float,
) -> dict[str, Any]:
    lower_text = text.lower()
    lower_path = relative_path.lower()
    combined = lower_path + "\n" + lower_text

    matched_terms = [
        term for term in terms if term.lower() in combined
    ]
    path_matches = sum(
        1 for term in terms if term.lower() in lower_path
    )
    occurrence_count = sum(
        min(combined.count(term.lower()), 5)
        for term in matched_terms
    )
    coverage = len(matched_terms) / max(len(terms), 1)

    normalized_query = " ".join(query.lower().split())
    normalized_text = " ".join(combined.split())
    exact_phrase = bool(
        normalized_query and normalized_query in normalized_text
    )

    evidence_date, date_source = _freshness_date(
        relative_path,
        mtime_ns,
    )
    current_intent = _query_has_current_intent(terms)

    lexical_bonus = max(
        -8.0,
        min(8.0, -float(fts_rank or 0.0)),
    )

    memory_bonus = _memory_priority(
        relative_path,
        source_type,
    ) * max(0.20, coverage)
    placeholder_penalty = (
        80.0
        if source_type == "memory"
        and "not populated yet" in lower_text
        else 0.0
    )

    score = (
        coverage * 180.0
        + min(occurrence_count, 20) * 2.5
        + path_matches * 8.0
        + (30.0 if exact_phrase else 0.0)
        + memory_bonus
        + _freshness_score(
            evidence_date,
            current_intent=current_intent,
        )
        + lexical_bonus
        - placeholder_penalty
    )

    modified_utc = None
    if mtime_ns:
        try:
            modified_utc = datetime.fromtimestamp(
                int(mtime_ns) / 1_000_000_000,
                tz=timezone.utc,
            ).isoformat(timespec="seconds")
        except (OSError, OverflowError, ValueError):
            modified_utc = None

    return {
        "score": round(score, 4),
        "matched_terms": matched_terms,
        "term_coverage": round(coverage, 4),
        "modified_utc": modified_utc,
        "freshness_date": (
            evidence_date.date().isoformat()
            if evidence_date
            else None
        ),
        "freshness_source": date_source,
    }


def _make_snippet(text: str, terms: list[str], max_chars: int) -> str:
    if len(text) <= max_chars:
        return text
    lower = text.lower()
    positions = [
        lower.find(term.lower())
        for term in terms
        if lower.find(term.lower()) >= 0
    ]
    position = min(positions) if positions else 0
    start = max(0, position - max_chars // 3)
    end = min(len(text), start + max_chars)
    start = max(0, end - max_chars)
    prefix = "…" if start > 0 else ""
    suffix = "…" if end < len(text) else ""
    return prefix + text[start:end].strip() + suffix


def search_index(
    project: str,
    query: str,
    *,
    top: int | None = None,
    max_chars: int | None = None,
) -> dict[str, Any]:
    project_id = normalize_project(project)
    limits = load_limits()
    maximum_results = int(limits.get("maximum_results", 3))
    requested_top = maximum_results if top is None else int(top)
    top = max(1, min(requested_top, maximum_results))
    if max_chars is None:
        max_chars = int(limits.get("initial_context_chars", 6000))
    max_chars = max(
        200,
        min(
            int(max_chars),
            int(limits.get("maximum_context_chars", 15000)),
        ),
    )

    database = index_db_path(project_id)
    if not database.exists():
        raise ConfigError(
            f"Index not found for '{project_id}'. Run: "
            f".\\work.ps1 index -Project {project_id}"
        )

    terms = _query_terms(query)
    if not terms:
        raise ConfigError(
            "Search query must contain at least one searchable term"
        )

    candidate_limit = min(max(top * 20, 24), 80)

    connection = sqlite3.connect(database)
    connection.row_factory = sqlite3.Row
    try:
        revision_row = connection.execute(
            "SELECT value FROM metadata WHERE key='memory_revision'"
        ).fetchone()
        indexed_memory_revision = int(revision_row[0]) if revision_row else -1
        row = connection.execute(
            "SELECT value FROM metadata WHERE key='fts_mode'"
        ).fetchone()
        fts_mode = row[0] if row else "plain"

        if fts_mode == "fts5":
            expression = " OR ".join(
                f'"{term.replace(chr(34), chr(34) * 2)}"'
                for term in terms
            )
            try:
                rows = connection.execute(
                    """
                    SELECT chunks_fts.relative_path,
                           chunks_fts.source_type,
                           chunks_fts.start_line,
                           chunks_fts.end_line,
                           chunks_fts.text,
                           bm25(chunks_fts) AS rank,
                           documents.mtime_ns
                    FROM chunks_fts
                    LEFT JOIN documents
                      ON documents.relative_path =
                         chunks_fts.relative_path
                     AND documents.source_type =
                         chunks_fts.source_type
                    WHERE chunks_fts MATCH ?
                    ORDER BY rank
                    LIMIT ?
                    """,
                    (expression, candidate_limit),
                ).fetchall()
            except sqlite3.OperationalError:
                rows = connection.execute(
                    """
                    SELECT chunks_fts.relative_path,
                           chunks_fts.source_type,
                           chunks_fts.start_line,
                           chunks_fts.end_line,
                           chunks_fts.text,
                           0.0 AS rank,
                           documents.mtime_ns
                    FROM chunks_fts
                    LEFT JOIN documents
                      ON documents.relative_path =
                         chunks_fts.relative_path
                     AND documents.source_type =
                         chunks_fts.source_type
                    WHERE lower(chunks_fts.text) LIKE ?
                    LIMIT ?
                    """,
                    (
                        f"%{terms[0].lower()}%",
                        candidate_limit,
                    ),
                ).fetchall()
        else:
            clauses = " OR ".join(
                "lower(chunks_plain.text) LIKE ?"
                for _ in terms
            )
            parameters = [
                f"%{term.lower()}%" for term in terms
            ]
            rows = connection.execute(
                f"""
                SELECT chunks_plain.relative_path,
                       chunks_plain.source_type,
                       chunks_plain.start_line,
                       chunks_plain.end_line,
                       chunks_plain.text,
                       0.0 AS rank,
                       documents.mtime_ns
                FROM chunks_plain
                LEFT JOIN documents
                  ON documents.relative_path =
                     chunks_plain.relative_path
                 AND documents.source_type =
                     chunks_plain.source_type
                WHERE {clauses}
                LIMIT ?
                """,
                (*parameters, candidate_limit),
            ).fetchall()
    finally:
        connection.close()

    ranked: list[dict[str, Any]] = []
    from .memory import memory_revision
    current_memory_revision = memory_revision(project_id)
    policy = _load_policy(project_id)
    root = project_root(project_id)
    allowed_memory = {"memory://" + path.relative_to(project_memory_dir(project_id)).as_posix()
                      for path in _memory_files(project_id)}
    for row in rows:
        display = str(row["relative_path"])
        if row["source_type"] == "memory":
            if display not in allowed_memory or indexed_memory_revision != current_memory_revision:
                continue
        elif _path_rejection(root, root / display, policy) is not None:
            continue
        metadata = _score_candidate(
            relative_path=str(row["relative_path"]),
            source_type=str(row["source_type"]),
            text=str(row["text"]),
            terms=terms,
            query=query,
            mtime_ns=(
                int(row["mtime_ns"])
                if row["mtime_ns"] is not None
                else None
            ),
            fts_rank=float(row["rank"] or 0.0),
        )
        ranked.append(
            {
                "path": str(row["relative_path"]),
                "source_type": str(row["source_type"]),
                "start_line": int(row["start_line"]),
                "end_line": int(row["end_line"]),
                "text": str(row["text"]),
                **metadata,
            }
        )

    ranked.sort(
        key=lambda item: (
            -float(item["score"]),
            item["path"].lower(),
            int(item["start_line"]),
        )
    )

    selected: list[dict[str, Any]] = []
    used_paths: set[str] = set()
    for item in ranked:
        key = item["path"].lower()
        if key in used_paths:
            continue
        selected.append(item)
        used_paths.add(key)
        if len(selected) >= top:
            break

    results: list[dict[str, Any]] = []
    remaining = max_chars
    for index, item in enumerate(selected):
        results_left = max(1, len(selected) - index)
        allowance = max(120, remaining // results_left)
        snippet = _make_snippet(
            item["text"],
            terms,
            allowance,
        )
        payload = {
            "path": item["path"],
            "source_type": item["source_type"],
            "start_line": item["start_line"],
            "end_line": item["end_line"],
            "snippet": snippet,
            "score": item["score"],
            "matched_terms": item["matched_terms"],
            "term_coverage": item["term_coverage"],
            "modified_utc": item["modified_utc"],
            "freshness_date": item["freshness_date"],
            "freshness_source": item["freshness_source"],
        }
        rendered_length = (
            len(snippet) + len(item["path"]) + 160
        )
        if rendered_length > remaining and results:
            break
        results.append(payload)
        remaining -= rendered_length
        if remaining <= 120:
            break

    return {
        "project": project_id,
        "query": query,
        "fts_mode": fts_mode,
        "max_results": top,
        "max_chars": max_chars,
        "current_intent": _query_has_current_intent(terms),
        "results": results,
    }


def index_status(project: str) -> dict[str, Any]:
    project_id = normalize_project(project)
    database = index_db_path(project_id)
    if not database.exists():
        return {
            "project": project_id,
            "exists": False,
            "database": str(database),
        }
    connection = sqlite3.connect(database)
    try:
        metadata = dict(connection.execute("SELECT key, value FROM metadata"))
        fts_mode = metadata.get("fts_mode", "plain")
        table = "chunks_fts" if fts_mode == "fts5" else "chunks_plain"
        chunk_count = connection.execute(
            f"SELECT COUNT(*) FROM {table}"
        ).fetchone()[0]
        document_count = connection.execute(
            "SELECT COUNT(*) FROM documents"
        ).fetchone()[0]
    finally:
        connection.close()
    return {
        "project": project_id,
        "exists": True,
        "database": str(database),
        "fts_mode": fts_mode,
        "documents": int(document_count),
        "chunks": int(chunk_count),
        "metadata": metadata,
    }
