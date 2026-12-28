"""Toplantı hafızası için thread başına bağlantı açan SQLite altyapısı."""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator
from uuid import uuid4


SCHEMA_VERSION = 4

_SCHEMA = """
CREATE TABLE IF NOT EXISTS meetings (
    meeting_id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    meeting_type TEXT,
    source_type TEXT NOT NULL CHECK (source_type IN ('live', 'synthetic', 'file')),
    is_synthetic INTEGER NOT NULL DEFAULT 0 CHECK (is_synthetic IN (0, 1)),
    meeting_datetime TEXT,
    started_at TEXT,
    ended_at TEXT,
    duration_seconds REAL CHECK (duration_seconds IS NULL OR duration_seconds >= 0),
    timezone TEXT,
    session_status TEXT,
    analysis_status TEXT,
    consent_confirmed INTEGER CHECK (consent_confirmed IS NULL OR consent_confirmed IN (0, 1)),
    devices_json TEXT NOT NULL DEFAULT '{}',
    audio_formats_json TEXT NOT NULL DEFAULT '{}',
    transcription_format_json TEXT,
    interim_transcripts_json TEXT NOT NULL DEFAULT '{}',
    timestamp_semantics TEXT,
    session_error TEXT,
    analysis_error TEXT,
    storage_error TEXT,
    metrics_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT
);

CREATE TABLE IF NOT EXISTS transcript_segments (
    meeting_id TEXT NOT NULL,
    segment_id TEXT NOT NULL,
    source TEXT NOT NULL CHECK (source IN ('MIC', 'SYSTEM')),
    timestamp_seconds REAL NOT NULL CHECK (timestamp_seconds >= 0),
    timestamp_semantics TEXT,
    text TEXT NOT NULL,
    is_final INTEGER NOT NULL CHECK (is_final IN (0, 1)),
    PRIMARY KEY (meeting_id, segment_id),
    FOREIGN KEY (meeting_id) REFERENCES meetings(meeting_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS meeting_analyses (
    analysis_id TEXT PRIMARY KEY,
    meeting_id TEXT NOT NULL,
    created_at TEXT,
    model_name TEXT,
    executive_summary TEXT,
    analysis_json TEXT NOT NULL,
    request_seconds REAL,
    token_usage_json TEXT,
    UNIQUE (meeting_id, analysis_id),
    FOREIGN KEY (meeting_id) REFERENCES meetings(meeting_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS actions (
    action_id TEXT PRIMARY KEY,
    meeting_id TEXT NOT NULL,
    analysis_id TEXT,
    action_title TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    owner TEXT,
    due_date TEXT,
    status TEXT NOT NULL DEFAULT 'taslak',
    original_due_date_expression TEXT,
    evidence_quote TEXT NOT NULL DEFAULT '',
    requires_confirmation INTEGER NOT NULL DEFAULT 1 CHECK (requires_confirmation IN (0, 1)),
    source_segment_ids_json TEXT NOT NULL DEFAULT '[]',
    is_current INTEGER NOT NULL DEFAULT 1 CHECK (is_current IN (0, 1)),
    FOREIGN KEY (meeting_id) REFERENCES meetings(meeting_id) ON DELETE CASCADE,
    FOREIGN KEY (analysis_id) REFERENCES meeting_analyses(analysis_id) ON DELETE SET NULL
);

CREATE TABLE IF NOT EXISTS action_segment_sources (
    action_id TEXT NOT NULL,
    meeting_id TEXT NOT NULL,
    segment_id TEXT NOT NULL,
    PRIMARY KEY (action_id, segment_id),
    FOREIGN KEY (action_id) REFERENCES actions(action_id) ON DELETE CASCADE,
    FOREIGN KEY (meeting_id, segment_id)
        REFERENCES transcript_segments(meeting_id, segment_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS action_history (
    history_id TEXT PRIMARY KEY,
    action_id TEXT NOT NULL,
    old_status TEXT,
    new_status TEXT NOT NULL,
    changed_at TEXT NOT NULL,
    source TEXT NOT NULL,
    source_detail TEXT,
    FOREIGN KEY (action_id) REFERENCES actions(action_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS legacy_imports (
    source_path TEXT PRIMARY KEY,
    content_sha256 TEXT NOT NULL,
    imported_at TEXT NOT NULL,
    imported_meeting_id TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS schema_migrations (
    version INTEGER PRIMARY KEY,
    applied_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_meetings_started_at ON meetings(started_at DESC);
CREATE INDEX IF NOT EXISTS idx_meetings_source_type ON meetings(source_type);
CREATE INDEX IF NOT EXISTS idx_meetings_status ON meetings(session_status, analysis_status);
CREATE INDEX IF NOT EXISTS idx_segments_meeting_time ON transcript_segments(meeting_id, timestamp_seconds);
CREATE INDEX IF NOT EXISTS idx_segments_source_final ON transcript_segments(meeting_id, source, is_final);
CREATE INDEX IF NOT EXISTS idx_analyses_meeting_created ON meeting_analyses(meeting_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_actions_meeting ON actions(meeting_id);
CREATE INDEX IF NOT EXISTS idx_actions_owner_status ON actions(owner, status);
CREATE INDEX IF NOT EXISTS idx_actions_due_date ON actions(due_date);
CREATE INDEX IF NOT EXISTS idx_action_sources_segment ON action_segment_sources(meeting_id, segment_id);
CREATE INDEX IF NOT EXISTS idx_action_history_action_time ON action_history(action_id, changed_at DESC);
"""

_AGENT_SCHEMA = """
CREATE TABLE IF NOT EXISTS agent_runs (
    run_id TEXT PRIMARY KEY,
    model_name TEXT NOT NULL,
    started_at TEXT NOT NULL,
    completed_at TEXT,
    status TEXT NOT NULL,
    request_count INTEGER NOT NULL DEFAULT 0,
    tool_count INTEGER NOT NULL DEFAULT 0,
    token_usage_json TEXT,
    error_code TEXT
);

CREATE TABLE IF NOT EXISTS agent_tool_events (
    event_id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL,
    tool_name TEXT NOT NULL,
    duration_ms REAL NOT NULL CHECK (duration_ms >= 0),
    success INTEGER NOT NULL CHECK (success IN (0, 1)),
    error_code TEXT,
    created_at TEXT NOT NULL,
    FOREIGN KEY (run_id) REFERENCES agent_runs(run_id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_agent_runs_started ON agent_runs(started_at DESC);
CREATE INDEX IF NOT EXISTS idx_agent_events_run_time ON agent_tool_events(run_id, created_at);
"""

_ACTION_RECONCILIATION_SCHEMA = """
CREATE TABLE IF NOT EXISTS action_update_proposals (
    proposal_id TEXT PRIMARY KEY,
    idempotency_key TEXT NOT NULL UNIQUE,
    meeting_id TEXT NOT NULL,
    action_id TEXT NOT NULL,
    related_action_id TEXT,
    proposal_kind TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('pending', 'approved', 'rejected', 'invalidated')),
    expected_status TEXT NOT NULL,
    expected_owner TEXT,
    expected_due_date TEXT,
    changes_status INTEGER NOT NULL DEFAULT 0 CHECK (changes_status IN (0, 1)),
    proposed_status TEXT,
    changes_owner INTEGER NOT NULL DEFAULT 0 CHECK (changes_owner IN (0, 1)),
    proposed_owner TEXT,
    changes_due_date INTEGER NOT NULL DEFAULT 0 CHECK (changes_due_date IN (0, 1)),
    proposed_due_date TEXT,
    source_segment_ids_json TEXT NOT NULL,
    evidence_quote TEXT NOT NULL,
    rationale TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    FOREIGN KEY (meeting_id) REFERENCES meetings(meeting_id) ON DELETE CASCADE,
    FOREIGN KEY (action_id) REFERENCES actions(action_id) ON DELETE CASCADE,
    FOREIGN KEY (related_action_id) REFERENCES actions(action_id) ON DELETE SET NULL
);

CREATE TABLE IF NOT EXISTS action_meeting_links (
    action_id TEXT NOT NULL,
    meeting_id TEXT NOT NULL,
    proposal_id TEXT NOT NULL,
    related_action_id TEXT,
    relation_type TEXT NOT NULL,
    source_segment_ids_json TEXT NOT NULL,
    evidence_quote TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (action_id, meeting_id, proposal_id),
    FOREIGN KEY (action_id) REFERENCES actions(action_id) ON DELETE CASCADE,
    FOREIGN KEY (meeting_id) REFERENCES meetings(meeting_id) ON DELETE CASCADE,
    FOREIGN KEY (proposal_id) REFERENCES action_update_proposals(proposal_id) ON DELETE CASCADE,
    FOREIGN KEY (related_action_id) REFERENCES actions(action_id) ON DELETE SET NULL
);

CREATE TABLE IF NOT EXISTS action_reconciliation_runs (
    meeting_id TEXT PRIMARY KEY,
    content_hash TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('running', 'completed', 'failed')),
    started_at TEXT NOT NULL,
    completed_at TEXT,
    candidate_count INTEGER NOT NULL DEFAULT 0,
    proposal_count INTEGER NOT NULL DEFAULT 0,
    error_code TEXT,
    FOREIGN KEY (meeting_id) REFERENCES meetings(meeting_id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_action_proposals_status_created ON action_update_proposals(status, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_action_proposals_meeting ON action_update_proposals(meeting_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_action_links_action_time ON action_meeting_links(action_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_action_links_meeting ON action_meeting_links(meeting_id, created_at DESC);
"""

_RECONCILIATION_HISTORY_SCHEMA = """
CREATE TABLE IF NOT EXISTS action_reconciliation_run_history (
    run_id TEXT PRIMARY KEY,
    meeting_id TEXT NOT NULL,
    content_hash TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('running', 'completed', 'failed')),
    started_at TEXT NOT NULL,
    completed_at TEXT,
    candidate_count INTEGER NOT NULL DEFAULT 0,
    proposal_count INTEGER NOT NULL DEFAULT 0,
    error_code TEXT,
    FOREIGN KEY (meeting_id) REFERENCES meetings(meeting_id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_action_reconciliation_history_meeting_time
    ON action_reconciliation_run_history(meeting_id, started_at DESC);
CREATE INDEX IF NOT EXISTS idx_action_reconciliation_history_time
    ON action_reconciliation_run_history(started_at DESC);
"""


class DatabaseError(sqlite3.Error):
    """SQLite bağlantısı veya şeması güvenle kullanılamadığında."""


class SQLiteDatabase:
    """Bağlantı nesnesi paylaşmaz; her çağrı ayrı sqlite3 bağlantısı açar."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path) if str(path) != ":memory:" else None
        self._memory_uri = (
            f"file:meetingmind-{uuid4().hex}?mode=memory&cache=shared"
            if self.path is None
            else None
        )
        self._anchor: sqlite3.Connection | None = None
        if self._memory_uri:
            self._anchor = sqlite3.connect(self._memory_uri, uri=True, timeout=5.0)
            self._configure(self._anchor)

    def _configure(self, connection: sqlite3.Connection) -> None:
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("PRAGMA busy_timeout = 5000")

    def connect(self) -> sqlite3.Connection:
        try:
            if self._memory_uri:
                connection = sqlite3.connect(self._memory_uri, uri=True, timeout=5.0)
            else:
                assert self.path is not None
                connection = sqlite3.connect(self.path, timeout=5.0)
            self._configure(connection)
            return connection
        except sqlite3.Error as exc:
            raise DatabaseError(f"SQLite bağlantısı açılamadı ({type(exc).__name__}).") from None

    @contextmanager
    def connection(self) -> Iterator[sqlite3.Connection]:
        connection = self.connect()
        try:
            yield connection
        finally:
            connection.close()

    @contextmanager
    def transaction(self, *, immediate: bool = True) -> Iterator[sqlite3.Connection]:
        with self.connection() as connection:
            try:
                connection.execute("BEGIN IMMEDIATE" if immediate else "BEGIN")
                yield connection
                connection.commit()
            except BaseException:
                connection.rollback()
                raise

    def initialize(self) -> None:
        if self.path is not None:
            self.path.parent.mkdir(parents=True, exist_ok=True)
        try:
            with self.connection() as connection:
                if self.path is not None:
                    connection.execute("PRAGMA journal_mode = WAL")
                version = int(connection.execute("PRAGMA user_version").fetchone()[0])
                if version > SCHEMA_VERSION:
                    raise DatabaseError(
                        f"Veritabanı şeması daha yeni (v{version}); uygulama v{SCHEMA_VERSION} destekliyor."
                    )
                if version == 0:
                    connection.execute("BEGIN IMMEDIATE")
                    try:
                        for statement in _SCHEMA.split(";"):
                            if statement.strip():
                                connection.execute(statement)
                        connection.execute(
                            "INSERT OR IGNORE INTO schema_migrations(version, applied_at) VALUES (?, ?)",
                            (1, datetime.now(timezone.utc).isoformat()),
                        )
                        connection.execute("PRAGMA user_version = 1")
                        connection.commit()
                    except Exception:
                        connection.rollback()
                        raise
                    version = 1
                if version == 1:
                    connection.execute("BEGIN IMMEDIATE")
                    try:
                        for statement in _AGENT_SCHEMA.split(";"):
                            if statement.strip():
                                connection.execute(statement)
                        connection.execute(
                            "INSERT OR IGNORE INTO schema_migrations(version, applied_at) VALUES (?, ?)",
                            (2, datetime.now(timezone.utc).isoformat()),
                        )
                        connection.execute("PRAGMA user_version = 2")
                        connection.commit()
                    except Exception:
                        connection.rollback()
                        raise
                    version = 2
                if version == 2:
                    connection.execute("BEGIN IMMEDIATE")
                    try:
                        for statement in _ACTION_RECONCILIATION_SCHEMA.split(";"):
                            if statement.strip():
                                connection.execute(statement)
                        connection.execute(
                            "INSERT OR IGNORE INTO schema_migrations(version, applied_at) VALUES (?, ?)",
                            (3, datetime.now(timezone.utc).isoformat()),
                        )
                        connection.execute("PRAGMA user_version = 3")
                        connection.commit()
                    except Exception:
                        connection.rollback()
                        raise
                    version = 3
                if version == 3:
                    connection.execute("BEGIN IMMEDIATE")
                    try:
                        for statement in _RECONCILIATION_HISTORY_SCHEMA.split(";"):
                            if statement.strip():
                                connection.execute(statement)
                        connection.execute(
                            "INSERT OR IGNORE INTO schema_migrations(version, applied_at) VALUES (?, ?)",
                            (4, datetime.now(timezone.utc).isoformat()),
                        )
                        connection.execute("PRAGMA user_version = 4")
                        connection.commit()
                    except Exception:
                        connection.rollback()
                        raise
        except DatabaseError:
            raise
        except sqlite3.Error as exc:
            raise DatabaseError(f"SQLite şeması oluşturulamadı ({type(exc).__name__}).") from None

    def close(self) -> None:
        if self._anchor is not None:
            self._anchor.close()
            self._anchor = None


__all__ = ["DatabaseError", "SCHEMA_VERSION", "SQLiteDatabase"]
