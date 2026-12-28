"""SQLite tabanlı kalıcı toplantı hafızası ve idempotent JSON içe aktarımı."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import re
import unicodedata
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4, uuid5

from app_config import get_app_paths, is_packaged
from data_access.meeting_repository import MeetingDataError, MeetingRecord, _duration_text, _parse_datetime
from database.sqlite_database import DatabaseError, SQLiteDatabase


_ID_NAMESPACE = UUID("ab85a6d9-648f-43d6-9502-d9751e39a6cd")
_COMPLETED_STATUSES = ("tamamlandı", "tamamlandi", "completed", "done", "closed", "iptal edildi", "cancelled")


def _validate_limit(value: int, *, maximum: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= maximum:
        raise MeetingDataError(f"limit 1 ile {maximum} arasında tam sayı olmalı.")
    return value


def _validate_optional_text(value: str | None, field: str, *, maximum: int) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or len(value) > maximum:
        raise MeetingDataError(f"{field} metni en fazla {maximum} karakter olabilir.")
    cleaned = value.strip()
    return cleaned or None


def _validate_iso_date(value: str | None, field: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise MeetingDataError(f"{field} ISO YYYY-MM-DD biçiminde olmalı.")
    try:
        return date.fromisoformat(value).isoformat()
    except ValueError:
        raise MeetingDataError(f"{field} ISO YYYY-MM-DD biçiminde olmalı.") from None


def _json(value: Any, *, fallback: Any) -> str:
    if value is None:
        value = fallback
    try:
        return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise MeetingDataError(f"Toplantı verisi JSON'a dönüştürülemedi ({type(exc).__name__}).") from None


def _load_json(value: str | None, fallback: Any) -> Any:
    if value is None:
        return fallback
    try:
        return json.loads(value)
    except (TypeError, json.JSONDecodeError) as exc:
        raise MeetingDataError(f"SQLite içindeki JSON alanı okunamadı ({type(exc).__name__}).") from None


def _bool_int(value: Any) -> int | None:
    return int(value) if isinstance(value, bool) else None


def _synthetic_series_key(title: str | None) -> str:
    """Sıralı test toplantılarında numarayı kaldırıp aynı demo serisini bulur."""
    value = unicodedata.normalize("NFKC", str(title or "")).casefold()
    value = re.sub(r"(?<=[a-zğüşöçıİ])(?=\d)", " ", value)
    sequence = re.search(r"\b(?:daily|test|demo)\s*0*\d+\b", value)
    if sequence:
        # Numara sonrasındaki "Sözlük Açık" gibi test başlıkları seri adının parçası değildir.
        value = value[:sequence.end()]
    value = re.sub(r"\s+0*\d+\s*$", "", value)
    value = re.sub(r"[^\w]+", " ", value, flags=re.UNICODE)
    return " ".join(value.split())


class SQLiteMeetingRepository:
    """Her işlemde kendi bağlantısını açar; bağlantıları Qt thread'leri arasında paylaşmaz."""

    def __init__(
        self,
        database_path: str | Path | None = None,
        *,
        project_root: Path | None = None,
    ) -> None:
        paths = get_app_paths(project_root=project_root) if project_root is not None else get_app_paths()
        self.project_root = project_root or paths.resource_root
        self.database_path = (
            Path(database_path)
            if database_path is not None and str(database_path) != ":memory:"
            else paths.database_path
        )
        self.database = SQLiteDatabase(database_path if database_path is not None else self.database_path)

    def initialize(self) -> None:
        try:
            self.database.initialize()
        except DatabaseError as exc:
            raise MeetingDataError(str(exc)) from None

    def initialize_and_migrate(self) -> int:
        self.initialize()
        # Dondurulmuş paket kaynaklarında geliştirme verisi arama veya içe aktarma.
        if is_packaged():
            return 0
        return self.migrate_legacy_json()

    def migrate_legacy_json(self) -> int:
        """JSON kaynaklarını tek transaction ile aktarır; kaynak dosyalara yazmaz."""
        sources: list[tuple[str, str, dict[str, Any]]] = []
        live_dir = self.project_root / "reports" / "meetings"
        fixture = self.project_root / "reports" / "test_analysis" / "meeting_analysis.json"
        for path in sorted(live_dir.glob("meeting_*.json")) if live_dir.is_dir() else []:
            sources.append(self._read_legacy_source(path, source_type="live"))
        if fixture.is_file():
            sources.append(self._read_legacy_source(fixture, source_type="synthetic"))

        if not sources:
            return 0
        imported = 0
        try:
            with self.database.transaction() as connection:
                for source_path, checksum, payload in sources:
                    existing = connection.execute(
                        "SELECT content_sha256 FROM legacy_imports WHERE source_path = ?",
                        (source_path,),
                    ).fetchone()
                    if existing and existing["content_sha256"] == checksum:
                        continue
                    self._upsert_meeting(connection, payload)
                    connection.execute(
                        """INSERT INTO legacy_imports(source_path, content_sha256, imported_at, imported_meeting_id)
                           VALUES (?, ?, ?, ?)
                           ON CONFLICT(source_path) DO UPDATE SET
                             content_sha256=excluded.content_sha256,
                             imported_at=excluded.imported_at,
                             imported_meeting_id=excluded.imported_meeting_id""",
                        (
                            source_path,
                            checksum,
                            datetime.now(timezone.utc).isoformat(),
                            str(payload["meeting_id"]),
                        ),
                    )
                    imported += 1
        except MeetingDataError as exc:
            raise MeetingDataError(
                f"JSON toplantı aktarımı geri alındı: {exc} Kaynak JSON dosyaları korunuyor."
            ) from None
        except (sqlite3.Error, OSError, ValueError, TypeError) as exc:
            raise MeetingDataError(
                f"JSON toplantı aktarımı geri alındı ({type(exc).__name__}); kaynak dosyalar korunuyor."
            ) from None
        return imported

    def _read_legacy_source(self, path: Path, *, source_type: str) -> tuple[str, str, dict[str, Any]]:
        try:
            raw = path.read_bytes()
            data = json.loads(raw.decode("utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError) as exc:
            raise MeetingDataError(
                f"JSON aktarımı hazırlanamadı ({path.name}, {type(exc).__name__}); veritabanı değiştirilmedi."
            ) from None
        if not isinstance(data, dict):
            raise MeetingDataError(f"JSON aktarımı hazırlanamadı ({path.name}); kök değer nesne olmalıdır.")
        if source_type == "synthetic":
            payload = {
                "meeting_id": "synthetic-analysis-20261203",
                "meeting_title": data.get("meeting_title") or "Başlıksız sentetik analiz",
                "meeting_type": None,
                "source_type": "synthetic",
                "is_synthetic": True,
                # Fixture'da başlangıç/bitiş/süre/transkript metadata'sı bulunmuyor.
                "meeting_datetime": None,
                "started_at": None,
                "ended_at": None,
                "duration_seconds": None,
                "timezone": None,
                "session_status": "synthetic_fixture",
                "analysis_status": "synthetic_fixture",
                "created_at": None,
                "transcript_segments": [],
                "interim_transcripts": {},
                "analysis": data,
            }
        else:
            payload = dict(data)
            payload["source_type"] = "live"
            payload["is_synthetic"] = False
        try:
            source_id = path.relative_to(self.project_root).as_posix()
        except ValueError:
            source_id = path.name
        return source_id, hashlib.sha256(raw).hexdigest(), payload

    def load_meetings(self) -> list[MeetingRecord]:
        try:
            with self.database.connection() as connection:
                rows = connection.execute("SELECT * FROM meetings").fetchall()
                records = [self._record_from_row(connection, row) for row in rows]
            return sorted(records, key=self._sort_key, reverse=True)
        except sqlite3.Error as exc:
            raise MeetingDataError(f"Toplantılar SQLite'tan okunamadı ({type(exc).__name__}).") from None

    def get_meeting(self, meeting_id: str) -> MeetingRecord | None:
        try:
            with self.database.connection() as connection:
                row = connection.execute(
                    "SELECT * FROM meetings WHERE meeting_id = ?", (meeting_id,)
                ).fetchone()
                return self._record_from_row(connection, row) if row else None
        except sqlite3.Error as exc:
            raise MeetingDataError(f"Toplantı okunamadı ({type(exc).__name__}).") from None

    def get_transcript(self, meeting_id: str, *, final_only: bool = True) -> list[dict[str, Any]]:
        clause = " AND is_final = 1" if final_only else ""
        try:
            with self.database.connection() as connection:
                rows = connection.execute(
                    """SELECT segment_id, source, timestamp_seconds, timestamp_semantics, text, is_final
                       FROM transcript_segments WHERE meeting_id = ?""" + clause +
                    " ORDER BY timestamp_seconds, segment_id",
                    (meeting_id,),
                ).fetchall()
            return [
                {
                    "segment_id": row["segment_id"],
                    "source": row["source"],
                    "timestamp_seconds": row["timestamp_seconds"],
                    "timestamp_semantics": row["timestamp_semantics"],
                    "text": row["text"],
                    "is_final": bool(row["is_final"]),
                }
                for row in rows
            ]
        except sqlite3.Error as exc:
            raise MeetingDataError(f"Toplantı transkripti okunamadı ({type(exc).__name__}).") from None

    def search_transcript_segments(
        self,
        meeting_id: str,
        *,
        keyword: str | None = None,
        limit: int = 8,
        include_synthetic: bool = False,
    ) -> list[dict[str, Any]]:
        limit = _validate_limit(limit, maximum=20)
        keyword = _validate_optional_text(keyword, "keyword", maximum=160)
        clauses = ["s.meeting_id = ?", "s.is_final = 1"]
        parameters: list[Any] = [meeting_id]
        if keyword:
            clauses.append("instr(lower(s.text), lower(?)) > 0")
            parameters.append(keyword)
        if not include_synthetic:
            clauses.append("m.source_type <> 'synthetic'")
        sql = """SELECT s.segment_id, s.source, s.timestamp_seconds, s.timestamp_semantics,
                        s.text, s.is_final
                 FROM transcript_segments s JOIN meetings m ON m.meeting_id=s.meeting_id
                 WHERE """ + " AND ".join(clauses) + " ORDER BY s.timestamp_seconds DESC LIMIT ?"
        parameters.append(limit)
        try:
            with self.database.connection() as connection:
                rows = connection.execute(sql, parameters).fetchall()
            results = [dict(row) for row in reversed(rows)]
            for result in results:
                result["is_final"] = bool(result["is_final"])
            return results
        except sqlite3.Error as exc:
            raise MeetingDataError(f"Transkript araması başarısız oldu ({type(exc).__name__}).") from None

    def search_meeting_history(
        self,
        *,
        title_query: str | None = None,
        date_from: str | None = None,
        date_to: str | None = None,
        keyword: str | None = None,
        include_synthetic: bool = False,
        limit: int = 10,
    ) -> list[dict[str, Any]]:
        limit = _validate_limit(limit, maximum=20)
        title_query = _validate_optional_text(title_query, "title_query", maximum=160)
        keyword = _validate_optional_text(keyword, "keyword", maximum=160)
        date_from = _validate_iso_date(date_from, "date_from")
        date_to = _validate_iso_date(date_to, "date_to")
        if date_from and date_to and date_from > date_to:
            raise MeetingDataError("date_from, date_to değerinden sonra olamaz.")
        clauses = ["1 = 1"]
        parameters: list[Any] = []
        if not include_synthetic:
            clauses.append("m.source_type <> 'synthetic'")
        if title_query:
            clauses.append("instr(lower(m.title), lower(?)) > 0")
            parameters.append(title_query)
        if date_from:
            clauses.append("substr(COALESCE(m.started_at, m.meeting_datetime, m.ended_at), 1, 10) >= ?")
            parameters.append(date_from)
        if date_to:
            clauses.append("substr(COALESCE(m.started_at, m.meeting_datetime, m.ended_at), 1, 10) <= ?")
            parameters.append(date_to)
        if keyword:
            clauses.append(
                "(EXISTS (SELECT 1 FROM transcript_segments s WHERE s.meeting_id=m.meeting_id "
                "AND s.is_final=1 AND instr(lower(s.text), lower(?))>0) "
                "OR EXISTS (SELECT 1 FROM meeting_analyses a WHERE a.meeting_id=m.meeting_id "
                "AND instr(lower(COALESCE(a.executive_summary,'')), lower(?))>0))"
            )
            parameters.extend((keyword, keyword))
        sql = """SELECT m.meeting_id, m.title, m.source_type, m.started_at, m.ended_at,
                        m.duration_seconds, m.session_status, m.analysis_status,
                        (SELECT a.executive_summary FROM meeting_analyses a
                         WHERE a.meeting_id=m.meeting_id ORDER BY a.created_at DESC, a.analysis_id DESC LIMIT 1)
                         AS executive_summary
                 FROM meetings m WHERE """ + " AND ".join(clauses) + " ORDER BY m.started_at DESC LIMIT ?"
        parameters.append(limit)
        try:
            with self.database.connection() as connection:
                rows = connection.execute(sql, parameters).fetchall()
                results = []
                for row in rows:
                    item = dict(row)
                    item["match_segments"] = []
                    if keyword:
                        matching = connection.execute(
                            """SELECT segment_id, source, timestamp_seconds, text FROM transcript_segments
                               WHERE meeting_id=? AND is_final=1 AND instr(lower(text),lower(?))>0
                               ORDER BY timestamp_seconds LIMIT 3""",
                            (item["meeting_id"], keyword),
                        ).fetchall()
                        item["match_segments"] = [
                            {**dict(match), "text": str(match["text"])[:420]}
                            for match in matching
                        ]
                    item["executive_summary"] = (
                        str(item["executive_summary"])[:700] if item["executive_summary"] else None
                    )
                    results.append(item)
            return results
        except sqlite3.Error as exc:
            raise MeetingDataError(f"Toplantı geçmişi aranamadı ({type(exc).__name__}).") from None

    def save_meeting(self, meeting: dict[str, Any]) -> Path:
        try:
            with self.database.transaction() as connection:
                self._upsert_meeting(connection, meeting)
            return self.database_path
        except MeetingDataError:
            raise
        except (sqlite3.Error, OSError, TypeError, ValueError) as exc:
            raise MeetingDataError(f"Toplantı SQLite'a kaydedilemedi ({type(exc).__name__}).") from None

    def save_transcript_segment(self, meeting_id: str, segment: dict[str, Any]) -> None:
        try:
            with self.database.transaction() as connection:
                exists = connection.execute(
                    "SELECT 1 FROM meetings WHERE meeting_id = ?", (meeting_id,)
                ).fetchone()
                if not exists:
                    raise MeetingDataError("Transkript segmenti için toplantı bulunamadı.")
                self._upsert_segment(connection, meeting_id, segment)
        except MeetingDataError:
            raise
        except (sqlite3.Error, TypeError, ValueError) as exc:
            raise MeetingDataError(f"Transkript segmenti kaydedilemedi ({type(exc).__name__}).") from None

    def save_analysis(
        self,
        meeting_id: str,
        analysis: dict[str, Any],
        *,
        model_name: str | None = None,
        created_at: str | None = None,
        request_seconds: float | None = None,
        token_usage: dict[str, Any] | None = None,
        analysis_status: str = "completed",
    ) -> None:
        try:
            with self.database.transaction() as connection:
                row = connection.execute(
                    "SELECT * FROM meetings WHERE meeting_id = ?", (meeting_id,)
                ).fetchone()
                if row is None:
                    raise MeetingDataError("Analiz kaydı için toplantı bulunamadı.")
                connection.execute(
                    "UPDATE meetings SET analysis_status = ?, analysis_error = NULL WHERE meeting_id = ?",
                    (analysis_status, meeting_id),
                )
                self._save_analysis(connection, meeting_id, analysis, model_name, created_at,
                                    request_seconds, token_usage)
        except MeetingDataError:
            raise
        except (sqlite3.Error, TypeError, ValueError) as exc:
            raise MeetingDataError(f"Toplantı analizi SQLite'a kaydedilemedi ({type(exc).__name__}).") from None

    def update_analysis_status(self, meeting_id: str, status: str, error: str | None = None) -> None:
        if status not in {"running", "failed"}:
            raise MeetingDataError("Analiz durumu desteklenmiyor.")
        if error is not None and (not isinstance(error, str) or len(error) > 1200):
            raise MeetingDataError("Analiz hata açıklaması geçersiz veya çok uzun.")
        try:
            with self.database.transaction() as connection:
                cursor = connection.execute(
                    "UPDATE meetings SET analysis_status=?,analysis_error=? WHERE meeting_id=?",
                    (status, error, meeting_id),
                )
                if cursor.rowcount != 1:
                    raise MeetingDataError("Analiz durumu güncellenecek toplantı bulunamadı.")
        except MeetingDataError:
            raise
        except sqlite3.Error as exc:
            raise MeetingDataError(f"Analiz durumu kaydedilemedi ({type(exc).__name__}).") from None

    def list_actions(
        self,
        *,
        action_id: str | None = None,
        title_query: str | None = None,
        meeting_id: str | None = None,
        owner: str | None = None,
        status: str | None = None,
        due_from: str | None = None,
        due_to: str | None = None,
        due_before: str | None = None,
        approved_only: bool = False,
        open_only: bool = False,
        include_synthetic: bool = False,
        limit: int = 25,
    ) -> list[dict[str, Any]]:
        limit = _validate_limit(limit, maximum=100)
        due_from = _validate_iso_date(due_from, "due_from")
        due_to = _validate_iso_date(due_to, "due_to")
        due_before = _validate_iso_date(due_before, "due_before")
        action_id = _validate_optional_text(action_id, "action_id", maximum=64)
        title_query = _validate_optional_text(title_query, "title_query", maximum=160)
        clauses = ["a.is_current = 1"]
        parameters: list[Any] = []
        if action_id is not None:
            clauses.append("a.action_id = ?")
            parameters.append(action_id)
        if title_query:
            clauses.append("(instr(lower(a.action_title),lower(?))>0 OR instr(lower(COALESCE(a.description,'')),lower(?))>0)")
            parameters.extend((title_query, title_query))
        for column, value in (
            ("a.meeting_id", meeting_id), ("a.owner", owner), ("a.status", status),
        ):
            if value is not None:
                clauses.append(f"{column} = ?")
                parameters.append(value)
        if due_from is not None:
            clauses.append("a.due_date >= ?")
            parameters.append(due_from)
        if due_to is not None:
            clauses.append("a.due_date <= ?")
            parameters.append(due_to)
        if due_before is not None:
            clauses.append("a.due_date < ?")
            parameters.append(due_before)
        if approved_only:
            clauses.append("a.requires_confirmation = 0")
        if open_only:
            clauses.append("lower(a.status) NOT IN (" + ",".join("?" for _ in _COMPLETED_STATUSES) + ")")
            parameters.extend(_COMPLETED_STATUSES)
        if not include_synthetic:
            clauses.append("m.source_type <> 'synthetic'")
        sql = """SELECT a.*, m.title AS meeting_title, m.started_at AS meeting_started_at,
                        m.source_type AS meeting_source_type, aa.created_at AS action_created_at
                 FROM actions a JOIN meetings m ON m.meeting_id = a.meeting_id
                 LEFT JOIN meeting_analyses aa ON aa.analysis_id = a.analysis_id
                 WHERE """ + " AND ".join(clauses) + " ORDER BY a.due_date IS NULL, a.due_date, m.started_at DESC LIMIT ?"
        parameters.append(limit)
        try:
            with self.database.connection() as connection:
                rows = connection.execute(sql, parameters).fetchall()
                result = []
                for row in rows:
                    item = dict(row)
                    item["requires_confirmation"] = bool(item["requires_confirmation"])
                    item["source_segment_ids"] = _load_json(item.pop("source_segment_ids_json"), [])
                    links = connection.execute(
                        """SELECT recent.meeting_id,recent.action_id AS primary_action_id,
                                  a.action_title AS primary_action_title,recent.related_action_id,
                                  related.action_title AS related_action_title,recent.relation_type,
                                  recent.evidence_quote,recent.source_segment_ids_json,recent.created_at,
                                  m.title AS meeting_title,m.started_at AS meeting_started_at
                           FROM (SELECT * FROM action_meeting_links WHERE action_id=? OR related_action_id=?
                                 ORDER BY created_at DESC LIMIT 8) recent
                           JOIN meetings m ON m.meeting_id=recent.meeting_id
                           LEFT JOIN actions a ON a.action_id=recent.action_id
                           LEFT JOIN actions related ON related.action_id=recent.related_action_id
                           ORDER BY recent.created_at ASC""",
                        (item["action_id"], item["action_id"]),
                    ).fetchall()
                    history = connection.execute(
                        """SELECT * FROM (SELECT old_status,new_status,changed_at,source FROM action_history
                           WHERE action_id=? ORDER BY changed_at DESC LIMIT 8) recent
                           ORDER BY changed_at ASC""",
                        (item["action_id"],),
                    ).fetchall()
                    item["related_meetings"] = []
                    for link in links:
                        link_item = dict(link)
                        link_item["source_segment_ids"] = _load_json(
                            link_item.pop("source_segment_ids_json"), []
                        )
                        item["related_meetings"].append(link_item)
                    item["status_history"] = [dict(change) for change in history]
                    result.append(item)
            return result
        except sqlite3.Error as exc:
            raise MeetingDataError(f"Aksiyonlar SQLite'tan okunamadı ({type(exc).__name__}).") from None

    def search_actions(
        self,
        *,
        action_id: str | None = None,
        meeting_id: str | None = None,
        title_query: str | None = None,
        status: str | None = None,
        include_synthetic: bool = False,
        limit: int = 20,
    ) -> list[dict[str, Any]]:
        """Açık/kapalı ayrımı yapmadan güncel aksiyon kayıtlarını arar."""
        if not any((action_id, meeting_id, title_query, status)):
            raise MeetingDataError("Aksiyon araması için kimlik, toplantı, başlık veya durum filtresi gerekli.")
        return self.list_actions(
            action_id=action_id,
            meeting_id=meeting_id,
            title_query=title_query,
            status=status,
            open_only=False,
            include_synthetic=include_synthetic,
            limit=limit,
        )

    def get_action(self, action_id: str, *, include_synthetic: bool = False) -> dict[str, Any] | None:
        sql = """SELECT a.*, m.title AS meeting_title, m.started_at AS meeting_started_at,
                        m.source_type AS meeting_source_type
                 FROM actions a JOIN meetings m ON m.meeting_id=a.meeting_id
                 WHERE a.action_id=? AND a.is_current=1"""
        parameters: list[Any] = [action_id]
        if not include_synthetic:
            sql += " AND m.source_type <> 'synthetic'"
        try:
            with self.database.connection() as connection:
                row = connection.execute(sql, parameters).fetchone()
            if row is None:
                return None
            result = dict(row)
            result["requires_confirmation"] = bool(result["requires_confirmation"])
            result["source_segment_ids"] = _load_json(result.pop("source_segment_ids_json"), [])
            return result
        except sqlite3.Error as exc:
            raise MeetingDataError(f"Aksiyon bilgisi okunamadı ({type(exc).__name__}).") from None

    def get_action_history(
        self,
        action_id: str,
        *,
        include_synthetic: bool = False,
        limit: int = 20,
    ) -> dict[str, Any] | None:
        action = self.get_action(action_id, include_synthetic=include_synthetic)
        if action is None:
            return None
        try:
            with self.database.connection() as connection:
                rows = connection.execute(
                    """SELECT old_status, new_status, changed_at, source
                       FROM action_history WHERE action_id=? ORDER BY changed_at DESC LIMIT ?""",
                    (action_id, _validate_limit(limit, maximum=50)),
                ).fetchall()
            return {
                "action": action,
                "history": [dict(row) for row in rows],
                "related_meetings": self.list_action_meeting_links(action_id, limit=10),
            }
        except sqlite3.Error as exc:
            raise MeetingDataError(f"Aksiyon geçmişi okunamadı ({type(exc).__name__}).") from None

    def get_reconciliation_context(
        self, meeting_id: str, *, include_synthetic: bool = False
    ) -> dict[str, Any] | None:
        try:
            with self.database.connection() as connection:
                meeting = connection.execute(
                    """SELECT meeting_id,title,source_type,started_at,analysis_status
                       FROM meetings WHERE meeting_id=?""", (meeting_id,)
                ).fetchone()
                if meeting is None or (meeting["source_type"] == "synthetic" and not include_synthetic):
                    return None
                analysis_row = connection.execute(
                    """SELECT analysis_json FROM meeting_analyses WHERE meeting_id=?
                       ORDER BY created_at DESC, analysis_id DESC LIMIT 1""", (meeting_id,)
                ).fetchone()
                segments = connection.execute(
                    """SELECT segment_id,source,timestamp_seconds,text,is_final
                       FROM transcript_segments WHERE meeting_id=? AND is_final=1
                       ORDER BY timestamp_seconds,segment_id LIMIT 80""", (meeting_id,)
                ).fetchall()
            analysis = _load_json(analysis_row["analysis_json"], {}) if analysis_row else {}
            return {
                **dict(meeting),
                "analysis": analysis if isinstance(analysis, dict) else {},
                "transcript_segments": [dict(row) for row in segments],
            }
        except (sqlite3.Error, TypeError, ValueError) as exc:
            raise MeetingDataError(f"Aksiyon eşleştirme verisi okunamadı ({type(exc).__name__}).") from None

    def find_action_candidates(
        self, meeting_id: str, keywords: list[str], *, include_synthetic: bool = False, limit: int = 20
    ) -> list[dict[str, Any]]:
        limit = _validate_limit(limit, maximum=30)
        terms = list(dict.fromkeys(
            value.strip().casefold() for value in keywords
            if isinstance(value, str) and 2 <= len(value.strip()) <= 80
        ))[:12]
        if not terms:
            return []
        # Türkçe Unicode casefold işlemini SQLite'ın ASCII lower() fonksiyonuna bırakmamak
        # için en fazla 200 yakın dönem aksiyonu yerel bellekte puanla.
        try:
            with self.database.connection() as connection:
                target = connection.execute(
                    "SELECT title,source_type FROM meetings WHERE meeting_id=?", (meeting_id,)
                ).fetchone()
                if target is None:
                    return []
                rows = connection.execute(
                    """SELECT a.action_id,a.meeting_id,a.action_title,a.description,a.owner,a.due_date,
                              a.status,a.requires_confirmation,a.evidence_quote,a.source_segment_ids_json,
                              m.title AS meeting_title,m.started_at AS meeting_started_at
                       FROM actions a JOIN meetings m ON m.meeting_id=a.meeting_id
                       JOIN meetings current_meeting ON current_meeting.meeting_id=?
                       WHERE a.is_current=1 AND a.meeting_id<>?
                         AND COALESCE(current_meeting.started_at,current_meeting.meeting_datetime) IS NOT NULL
                         AND COALESCE(m.started_at,m.meeting_datetime) <
                             COALESCE(current_meeting.started_at,current_meeting.meeting_datetime)
                         AND ((m.source_type='synthetic') = (current_meeting.source_type='synthetic'))
                         AND (? OR current_meeting.source_type<>'synthetic')
                       ORDER BY m.started_at DESC,a.action_id LIMIT 200""",
                    (meeting_id, meeting_id, int(include_synthetic)),
                ).fetchall()
            results: list[tuple[int, str, dict[str, Any]]] = []
            target_series = (
                _synthetic_series_key(target["title"])
                if target["source_type"] == "synthetic" and include_synthetic else None
            )
            for row in rows:
                item = dict(row)
                if target_series is not None and _synthetic_series_key(item.get("meeting_title")) != target_series:
                    continue
                title = str(item.get("action_title", "")).casefold()
                description = str(item.get("description", "")).casefold()
                owner_text = str(item.get("owner") or "").casefold()
                meeting_title = str(item.get("meeting_title", "")).casefold()
                score = sum(
                    (4 if term in title else 0)
                    + (2 if term in description else 0)
                    + (1 if term in owner_text else 0)
                    + (1 if term in meeting_title else 0)
                    for term in terms
                )
                if score <= 0:
                    continue
                item["requires_confirmation"] = bool(item["requires_confirmation"])
                item["source_segment_ids"] = _load_json(item.pop("source_segment_ids_json"), [])
                started = str(item.get("meeting_started_at") or "")
                results.append((score, started, item))
            results.sort(key=lambda result: (result[0], result[1]), reverse=True)
            return [item for _score, _started, item in results[:limit]]
        except sqlite3.Error as exc:
            raise MeetingDataError(f"Aksiyon adayları aranamadı ({type(exc).__name__}).") from None

    def get_action_reconciliation_run(self, meeting_id: str) -> dict[str, Any] | None:
        try:
            with self.database.connection() as connection:
                row = connection.execute(
                    "SELECT * FROM action_reconciliation_runs WHERE meeting_id=?", (meeting_id,)
                ).fetchone()
            return dict(row) if row else None
        except sqlite3.Error as exc:
            raise MeetingDataError(f"Eşleştirme durumu okunamadı ({type(exc).__name__}).") from None

    def start_action_reconciliation_run(
        self, meeting_id: str, content_hash: str, started_at: str, candidate_count: int
    ) -> None:
        try:
            with self.database.transaction() as connection:
                previous = connection.execute(
                    """SELECT content_hash,status,started_at,completed_at,candidate_count,proposal_count,error_code
                       FROM action_reconciliation_runs WHERE meeting_id=?""",
                    (meeting_id,),
                ).fetchone()
                if previous is not None:
                    connection.execute(
                        """INSERT INTO action_reconciliation_run_history
                           (run_id,meeting_id,content_hash,status,started_at,completed_at,
                            candidate_count,proposal_count,error_code)
                           VALUES(?,?,?,?,?,?,?,?,?)""",
                        (
                            uuid4().hex, meeting_id, previous["content_hash"], previous["status"],
                            previous["started_at"], previous["completed_at"], previous["candidate_count"],
                            previous["proposal_count"], previous["error_code"],
                        ),
                    )
                connection.execute(
                    """INSERT INTO action_reconciliation_runs
                       (meeting_id,content_hash,status,started_at,candidate_count,proposal_count,error_code)
                       VALUES(?,?,'running',?,?,0,NULL)
                       ON CONFLICT(meeting_id) DO UPDATE SET content_hash=excluded.content_hash,
                       status='running',started_at=excluded.started_at,completed_at=NULL,
                       candidate_count=excluded.candidate_count,proposal_count=0,error_code=NULL""",
                    (meeting_id, content_hash, started_at, candidate_count),
                )
        except sqlite3.Error as exc:
            raise MeetingDataError(f"Eşleştirme çalıştırması başlatılamadı ({type(exc).__name__}).") from None

    def finish_action_reconciliation_run(
        self, meeting_id: str, *, status: str, completed_at: str,
        proposal_count: int, error_code: str | None = None
    ) -> None:
        if status not in {"completed", "failed"}:
            raise MeetingDataError("Eşleştirme sonucu geçersiz.")
        try:
            with self.database.transaction() as connection:
                connection.execute(
                    """UPDATE action_reconciliation_runs SET status=?,completed_at=?,
                       proposal_count=?,error_code=? WHERE meeting_id=?""",
                    (status, completed_at, proposal_count, error_code, meeting_id),
                )
        except sqlite3.Error as exc:
            raise MeetingDataError(f"Eşleştirme sonucu kaydedilemedi ({type(exc).__name__}).") from None

    def save_action_update_proposals(
        self, meeting_id: str, proposals: list[dict[str, Any]], *, include_synthetic: bool = False
    ) -> int:
        allowed_kinds = {
            "repeated", "progress", "completed", "new_blocker", "blocker_resolved",
            "due_date_changed", "owner_changed",
        }
        now = datetime.now(timezone.utc).isoformat()
        inserted = 0
        try:
            with self.database.transaction() as connection:
                meeting = connection.execute(
                    "SELECT source_type FROM meetings WHERE meeting_id=?", (meeting_id,)
                ).fetchone()
                if meeting is None or (meeting["source_type"] == "synthetic" and not include_synthetic):
                    raise MeetingDataError("Sentetik veya bulunmayan toplantı için eşleştirme önerisi yazılamaz.")
                valid_segments = {
                    row["segment_id"]: row["text"]
                    for row in connection.execute(
                        "SELECT segment_id,text FROM transcript_segments WHERE meeting_id=? AND is_final=1",
                        (meeting_id,),
                    ).fetchall()
                }
                for proposal in proposals:
                    if proposal.get("proposal_kind") not in allowed_kinds:
                        raise MeetingDataError("Eşleştirme türü doğrulanamadı.")
                    action_id = proposal.get("action_id")
                    action = connection.execute(
                        """SELECT a.meeting_id,a.status,a.owner,a.due_date,m.source_type
                           FROM actions a JOIN meetings m ON m.meeting_id=a.meeting_id
                           WHERE a.action_id=? AND a.is_current=1""", (action_id,)
                    ).fetchone()
                    if action is None or action["meeting_id"] == meeting_id or (
                        (action["source_type"] == "synthetic") != (meeting["source_type"] == "synthetic")
                    ):
                        raise MeetingDataError("Eşleştirilen aksiyon aynı sentetik/gerçek kaynak kapsamına ait değil.")
                    related_id = proposal.get("related_action_id")
                    if related_id:
                        related = connection.execute(
                            "SELECT meeting_id FROM actions WHERE action_id=? AND is_current=1", (related_id,)
                        ).fetchone()
                        if related is None or related["meeting_id"] != meeting_id:
                            raise MeetingDataError("İlişkili aksiyon bu toplantıya ait değil.")
                    source_ids = proposal.get("source_segment_ids")
                    if not isinstance(source_ids, list) or not source_ids or any(
                        segment_id not in valid_segments for segment_id in source_ids
                    ):
                        raise MeetingDataError("Kaynak segmentler mevcut final transkripte ait değil.")
                    quote = proposal.get("evidence_quote")
                    if not isinstance(quote, str) or not quote.strip() or not any(
                        quote in valid_segments[segment_id] for segment_id in source_ids
                    ):
                        combined = "\n".join(valid_segments[segment_id] for segment_id in source_ids)
                        if not isinstance(quote, str) or not quote.strip() or quote not in combined:
                            raise MeetingDataError("Kanıt alıntısı kaynak transkriptte bulunamadı.")
                    cursor = connection.execute(
                        """INSERT OR IGNORE INTO action_update_proposals
                           (proposal_id,idempotency_key,meeting_id,action_id,related_action_id,proposal_kind,
                            status,expected_status,expected_owner,expected_due_date,changes_status,proposed_status,
                            changes_owner,proposed_owner,changes_due_date,proposed_due_date,source_segment_ids_json,
                            evidence_quote,rationale,created_at,updated_at)
                           VALUES(?,?,?,?,?,?,'pending',?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                        (
                            proposal["proposal_id"], proposal["idempotency_key"], meeting_id, action_id,
                            related_id, proposal["proposal_kind"], action["status"], action["owner"], action["due_date"],
                            int(bool(proposal.get("changes_status"))), proposal.get("proposed_status"),
                            int(bool(proposal.get("changes_owner"))), proposal.get("proposed_owner"),
                            int(bool(proposal.get("changes_due_date"))), proposal.get("proposed_due_date"),
                            _json(source_ids, fallback=[]), quote, str(proposal.get("rationale", ""))[:800], now, now,
                        ),
                    )
                    inserted += cursor.rowcount
            return inserted
        except MeetingDataError:
            raise
        except (sqlite3.Error, KeyError, TypeError, ValueError) as exc:
            raise MeetingDataError(f"Eşleştirme önerileri kaydedilemedi ({type(exc).__name__}).") from None

    def list_action_update_proposals(
        self, *, status: str | None = "pending", include_synthetic: bool = False, limit: int = 50
    ) -> list[dict[str, Any]]:
        limit = _validate_limit(limit, maximum=100)
        allowed_statuses = {"pending", "approved", "rejected", "invalidated"}
        if status is not None and status not in allowed_statuses:
            raise MeetingDataError("Öneri durumu geçersiz.")
        clauses = ["1=1"]
        parameters: list[Any] = []
        if status is not None:
            clauses.append("p.status=?")
            parameters.append(status)
        if not include_synthetic:
            clauses.append("m.source_type <> 'synthetic'")
        parameters.append(limit)
        try:
            with self.database.connection() as connection:
                rows = connection.execute(
                    """SELECT p.*, a.action_title, a.description, a.meeting_id AS action_source_meeting_id,
                              source_meeting.title AS action_source_meeting_title,
                              source_meeting.started_at AS action_source_meeting_started_at,
                              a.status AS current_status,
                              a.owner AS current_owner,
                              a.due_date AS current_due_date, m.title AS meeting_title,
                              m.started_at AS meeting_started_at, r.action_title AS related_action_title
                       FROM action_update_proposals p
                       JOIN actions a ON a.action_id=p.action_id
                       JOIN meetings source_meeting ON source_meeting.meeting_id=a.meeting_id
                       JOIN meetings m ON m.meeting_id=p.meeting_id
                       LEFT JOIN actions r ON r.action_id=p.related_action_id
                       WHERE """ + " AND ".join(clauses) + " ORDER BY p.created_at DESC LIMIT ?",
                    parameters,
                ).fetchall()
            results = []
            for row in rows:
                item = dict(row)
                item["source_segment_ids"] = _load_json(item.pop("source_segment_ids_json"), [])
                for key in ("changes_status", "changes_owner", "changes_due_date"):
                    item[key] = bool(item[key])
                results.append(item)
            return results
        except sqlite3.Error as exc:
            raise MeetingDataError(f"Aksiyon önerileri okunamadı ({type(exc).__name__}).") from None

    def approve_action_update_proposal(self, proposal_id: str) -> str:
        now = datetime.now(timezone.utc).isoformat()
        try:
            with self.database.transaction() as connection:
                proposal = connection.execute(
                    "SELECT * FROM action_update_proposals WHERE proposal_id=?", (proposal_id,)
                ).fetchone()
                if proposal is None or proposal["status"] != "pending":
                    raise MeetingDataError("Onay bekleyen öneri bulunamadı.")
                action = connection.execute(
                    """SELECT a.status,a.owner,a.due_date,action_meeting.source_type AS action_source_type,
                              proposal_meeting.source_type AS proposal_source_type,
                              related_meeting.source_type AS related_source_type
                       FROM actions a
                       JOIN meetings action_meeting ON action_meeting.meeting_id=a.meeting_id
                       JOIN meetings proposal_meeting ON proposal_meeting.meeting_id=?
                       LEFT JOIN actions related_action ON related_action.action_id=? AND related_action.is_current=1
                       LEFT JOIN meetings related_meeting ON related_meeting.meeting_id=related_action.meeting_id
                       WHERE a.action_id=? AND a.is_current=1""",
                    (proposal["meeting_id"], proposal["related_action_id"], proposal["action_id"]),
                ).fetchone()
                if action is None or (
                    (action["action_source_type"] == "synthetic") !=
                    (action["proposal_source_type"] == "synthetic")
                ) or (
                    proposal["related_action_id"] is not None and (
                        action["related_source_type"] is None or
                        ((action["related_source_type"] == "synthetic") !=
                         (action["proposal_source_type"] == "synthetic"))
                    )
                ) or any(
                    action[field] != proposal[expected]
                    for field, expected in (("status", "expected_status"), ("owner", "expected_owner"), ("due_date", "expected_due_date"))
                ):
                    connection.execute(
                        "UPDATE action_update_proposals SET status='invalidated',updated_at=? WHERE proposal_id=?",
                        (now, proposal_id),
                    )
                    return "invalidated"

                new_status = proposal["proposed_status"] if proposal["changes_status"] else action["status"]
                new_owner = proposal["proposed_owner"] if proposal["changes_owner"] else action["owner"]
                new_due = proposal["proposed_due_date"] if proposal["changes_due_date"] else action["due_date"]
                connection.execute(
                    """UPDATE actions SET status=?,owner=?,due_date=?,requires_confirmation=0
                       WHERE action_id=? AND is_current=1""",
                    (new_status, new_owner, new_due, proposal["action_id"]),
                )
                connection.execute(
                    """INSERT INTO action_history
                       (history_id,action_id,old_status,new_status,changed_at,source,source_detail)
                       VALUES(?,?,?,?,?,'ai_approved',?)""",
                    (uuid4().hex, proposal["action_id"], action["status"], new_status, now,
                     f"Öneri {proposal_id} kullanıcı onayıyla uygulandı ({proposal['proposal_kind']})."),
                )
                connection.execute(
                    """INSERT OR IGNORE INTO action_meeting_links
                       (action_id,meeting_id,proposal_id,related_action_id,relation_type,
                        source_segment_ids_json,evidence_quote,created_at)
                       VALUES(?,?,?,?,?,?,?,?)""",
                    (proposal["action_id"], proposal["meeting_id"], proposal_id,
                     proposal["related_action_id"], proposal["proposal_kind"],
                     proposal["source_segment_ids_json"], proposal["evidence_quote"], now),
                )
                connection.execute(
                    "UPDATE action_update_proposals SET status='approved',updated_at=? WHERE proposal_id=?",
                    (now, proposal_id),
                )
            return "approved"
        except MeetingDataError:
            raise
        except sqlite3.Error as exc:
            raise MeetingDataError(f"Aksiyon önerisi uygulanamadı ({type(exc).__name__}).") from None

    def reject_action_update_proposal(self, proposal_id: str) -> bool:
        try:
            with self.database.transaction() as connection:
                cursor = connection.execute(
                    """UPDATE action_update_proposals SET status='rejected',updated_at=?
                       WHERE proposal_id=? AND status='pending'""",
                    (datetime.now(timezone.utc).isoformat(), proposal_id),
                )
                return cursor.rowcount == 1
        except sqlite3.Error as exc:
            raise MeetingDataError(f"Aksiyon önerisi reddedilemedi ({type(exc).__name__}).") from None

    def list_action_reconciliation_runs(
        self, *, include_synthetic: bool = False, limit: int = 10
    ) -> list[dict[str, Any]]:
        try:
            with self.database.connection() as connection:
                rows = connection.execute(
                    """SELECT r.run_id,r.meeting_id,r.status,r.started_at,r.completed_at,r.candidate_count,
                              r.proposal_count,r.error_code,m.title AS meeting_title,m.started_at AS meeting_started_at
                       FROM (
                           SELECT run_id,meeting_id,status,started_at,completed_at,candidate_count,proposal_count,error_code
                           FROM action_reconciliation_run_history
                           UNION ALL
                           SELECT NULL AS run_id,meeting_id,status,started_at,completed_at,candidate_count,proposal_count,error_code
                           FROM action_reconciliation_runs
                       ) r JOIN meetings m ON m.meeting_id=r.meeting_id
                       WHERE (? OR m.source_type <> 'synthetic')
                       ORDER BY r.started_at DESC LIMIT ?""",
                    (int(include_synthetic), _validate_limit(limit, maximum=50)),
                ).fetchall()
            return [dict(row) for row in rows]
        except sqlite3.Error as exc:
            raise MeetingDataError(f"Eşleştirme durumları okunamadı ({type(exc).__name__}).") from None

    def list_action_meeting_links(self, action_id: str, *, limit: int = 20) -> list[dict[str, Any]]:
        try:
            with self.database.connection() as connection:
                rows = connection.execute(
                    """SELECT l.action_id AS primary_action_id,a.action_title AS primary_action_title,
                              l.meeting_id,l.related_action_id,r.action_title AS related_action_title,
                              l.relation_type,l.evidence_quote,
                              l.source_segment_ids_json,l.created_at,m.title AS meeting_title,
                              m.started_at AS meeting_started_at
                       FROM action_meeting_links l JOIN meetings m ON m.meeting_id=l.meeting_id
                       LEFT JOIN actions a ON a.action_id=l.action_id
                       LEFT JOIN actions r ON r.action_id=l.related_action_id
                       WHERE l.action_id=? OR l.related_action_id=? ORDER BY l.created_at DESC LIMIT ?""",
                    (action_id, action_id, _validate_limit(limit, maximum=50)),
                ).fetchall()
            result = []
            for row in rows:
                item = dict(row)
                item["source_segment_ids"] = _load_json(item.pop("source_segment_ids_json"), [])
                result.append(item)
            return result
        except sqlite3.Error as exc:
            raise MeetingDataError(f"Aksiyon toplantı bağlantıları okunamadı ({type(exc).__name__}).") from None

    def list_action_status_history(self, action_id: str, *, limit: int = 20) -> list[dict[str, Any]]:
        try:
            with self.database.connection() as connection:
                rows = connection.execute(
                    """SELECT old_status,new_status,changed_at,source FROM action_history
                       WHERE action_id=? ORDER BY changed_at DESC LIMIT ?""",
                    (action_id, _validate_limit(limit, maximum=50)),
                ).fetchall()
            return [dict(row) for row in rows]
        except sqlite3.Error as exc:
            raise MeetingDataError(f"Aksiyon durum geçmişi okunamadı ({type(exc).__name__}).") from None

    def get_reporting_snapshot(
        self, *, include_synthetic: bool = False
    ) -> dict[str, list[dict[str, Any]]]:
        """Rapor servisi için salt okunur toplantı, aksiyon, geçmiş ve ilişki verisi."""
        meeting_filter = "" if include_synthetic else "WHERE m.source_type <> 'synthetic'"
        history_filter = "" if include_synthetic else "AND m.source_type <> 'synthetic'"
        relation_filter = "" if include_synthetic else (
            "AND source_meeting.source_type <> 'synthetic' "
            "AND (related_meeting.source_type IS NULL OR related_meeting.source_type <> 'synthetic')"
        )
        try:
            with self.database.connection() as connection:
                meetings = connection.execute(
                    f"""SELECT m.meeting_id,m.title,m.meeting_type,m.source_type,m.is_synthetic,
                               m.meeting_datetime,m.started_at,m.ended_at,m.duration_seconds,m.timezone,
                               m.session_status,m.analysis_status,ma.analysis_json
                        FROM meetings m
                        LEFT JOIN meeting_analyses ma ON ma.analysis_id=(
                            SELECT analysis_id FROM meeting_analyses
                            WHERE meeting_id=m.meeting_id
                            ORDER BY created_at DESC,analysis_id DESC LIMIT 1
                        ) {meeting_filter}
                        ORDER BY COALESCE(m.started_at,m.meeting_datetime,m.ended_at),m.meeting_id"""
                ).fetchall()
                actions = connection.execute(
                    f"""SELECT a.action_id,a.meeting_id,a.action_title,a.description,a.owner,a.due_date,
                               a.status,a.original_due_date_expression,a.requires_confirmation,
                               a.source_segment_ids_json,m.title AS meeting_title,
                               m.started_at AS meeting_started_at,m.source_type AS meeting_source_type
                        FROM actions a JOIN meetings m ON m.meeting_id=a.meeting_id
                        WHERE a.is_current=1 {'' if include_synthetic else "AND m.source_type <> 'synthetic'"}
                        ORDER BY m.started_at,a.action_id"""
                ).fetchall()
                history = connection.execute(
                    f"""SELECT h.action_id,h.old_status,h.new_status,h.changed_at,h.source,
                               a.meeting_id AS origin_meeting_id
                        FROM action_history h JOIN actions a ON a.action_id=h.action_id
                        JOIN meetings m ON m.meeting_id=a.meeting_id
                        WHERE a.is_current=1 {history_filter}
                        ORDER BY h.changed_at,h.history_id"""
                ).fetchall()
                links = connection.execute(
                    f"""SELECT l.action_id,l.related_action_id,l.meeting_id,l.relation_type,
                               source_meeting.source_type AS source_meeting_type,
                               related.meeting_id AS related_meeting_id,
                               related_meeting.source_type AS related_meeting_type
                        FROM action_meeting_links l
                        JOIN actions source_action ON source_action.action_id=l.action_id
                        JOIN meetings source_meeting ON source_meeting.meeting_id=source_action.meeting_id
                        LEFT JOIN actions related ON related.action_id=l.related_action_id
                        LEFT JOIN meetings related_meeting ON related_meeting.meeting_id=related.meeting_id
                        WHERE 1=1 {relation_filter}
                        ORDER BY l.created_at,l.proposal_id"""
                ).fetchall()

            meeting_items = []
            for row in meetings:
                item = dict(row)
                item["analysis"] = _load_json(item.pop("analysis_json"), {})
                if not isinstance(item["analysis"], dict):
                    item["analysis"] = {}
                item["is_synthetic"] = bool(item["is_synthetic"])
                meeting_items.append(item)
            action_items = []
            for row in actions:
                item = dict(row)
                item["requires_confirmation"] = bool(item["requires_confirmation"])
                item["source_segment_ids"] = _load_json(item.pop("source_segment_ids_json"), [])
                action_items.append(item)
            return {
                "meetings": meeting_items,
                "actions": action_items,
                "history": [dict(row) for row in history],
                "links": [dict(row) for row in links],
            }
        except (sqlite3.Error, TypeError, ValueError) as exc:
            raise MeetingDataError(f"Rapor verisi SQLite'tan okunamadı ({type(exc).__name__}).") from None

    def start_agent_run(self, run_id: str, model_name: str, started_at: str) -> None:
        try:
            with self.database.transaction() as connection:
                connection.execute(
                    "INSERT INTO agent_runs(run_id,model_name,started_at,status) VALUES(?,?,?,'running')",
                    (run_id, model_name, started_at),
                )
        except sqlite3.Error as exc:
            raise MeetingDataError(f"Agent çalıştırması kaydedilemedi ({type(exc).__name__}).") from None

    def record_agent_tool_event(
        self,
        run_id: str,
        tool_name: str,
        duration_ms: float,
        *,
        success: bool,
        error_code: str | None = None,
    ) -> None:
        try:
            with self.database.transaction() as connection:
                connection.execute(
                    """INSERT INTO agent_tool_events
                       (event_id,run_id,tool_name,duration_ms,success,error_code,created_at)
                       VALUES(?,?,?,?,?,?,?)""",
                    (uuid4().hex, run_id, tool_name, max(0.0, duration_ms), int(success), error_code,
                     datetime.now(timezone.utc).isoformat()),
                )
                connection.execute("UPDATE agent_runs SET tool_count=tool_count+1 WHERE run_id=?", (run_id,))
        except sqlite3.Error as exc:
            raise MeetingDataError(f"Agent araç kaydı yazılamadı ({type(exc).__name__}).") from None

    def finish_agent_run(
        self,
        run_id: str,
        *,
        status: str,
        completed_at: str,
        request_count: int,
        token_usage: dict[str, int] | None,
        error_code: str | None = None,
    ) -> None:
        try:
            with self.database.transaction() as connection:
                connection.execute(
                    """UPDATE agent_runs SET completed_at=?, status=?, request_count=?,
                       token_usage_json=?, error_code=? WHERE run_id=?""",
                    (completed_at, status, request_count,
                     _json(token_usage, fallback=None) if token_usage is not None else None,
                     error_code, run_id),
                )
        except sqlite3.Error as exc:
            raise MeetingDataError(f"Agent çalıştırma sonucu yazılamadı ({type(exc).__name__}).") from None

    def record_action_status_change(
        self,
        action_id: str,
        new_status: str,
        *,
        user_confirmed: bool,
        source: str = "user",
        source_detail: str | None = None,
        changed_at: str | None = None,
        expected_status: str | None = None,
    ) -> None:
        if not user_confirmed:
            raise MeetingDataError("Aksiyon durumu değişikliği için kullanıcı onayı gerekir.")
        if not new_status.strip() or not source.strip():
            raise MeetingDataError("Yeni durum ve değişiklik kaynağı boş olamaz.")
        try:
            with self.database.transaction() as connection:
                row = connection.execute(
                    "SELECT status FROM actions WHERE action_id = ? AND is_current = 1", (action_id,)
                ).fetchone()
                if row is None:
                    raise MeetingDataError("Güncellenecek aksiyon bulunamadı.")
                old_status = row["status"]
                if expected_status is not None and old_status != expected_status:
                    raise MeetingDataError("Aksiyon durumu öneriden sonra değişmiş; güncelleme iptal edildi.")
                history_time = changed_at or datetime.now(timezone.utc).isoformat()
                connection.execute(
                    "UPDATE actions SET status = ?, requires_confirmation = 0 WHERE action_id = ?",
                    (new_status, action_id),
                )
                connection.execute(
                    """INSERT INTO action_history
                       (history_id, action_id, old_status, new_status, changed_at, source, source_detail)
                       VALUES (?, ?, ?, ?, ?, ?, ?)""",
                    (
                        uuid4().hex,
                        action_id,
                        old_status,
                        new_status,
                        history_time,
                        source,
                        source_detail,
                    ),
                )
        except MeetingDataError:
            raise
        except sqlite3.Error as exc:
            raise MeetingDataError(f"Aksiyon geçmişi kaydedilemedi ({type(exc).__name__}).") from None

    def _upsert_meeting(self, connection: sqlite3.Connection, meeting: dict[str, Any]) -> None:
        meeting_id = meeting.get("meeting_id")
        title = meeting.get("meeting_title") or meeting.get("title")
        if not isinstance(meeting_id, str) or not meeting_id.strip():
            raise MeetingDataError("Toplantı kimliği boş veya geçersiz.")
        if not isinstance(title, str) or not title.strip():
            raise MeetingDataError(f"Toplantı başlığı eksik ({meeting_id}).")
        source_type = meeting.get("source_type") or ("synthetic" if meeting.get("is_synthetic") else "live")
        if source_type not in {"live", "synthetic", "file"}:
            raise MeetingDataError(f"Desteklenmeyen toplantı kaynak türü: {source_type}.")
        connection.execute(
            """INSERT INTO meetings (
                meeting_id, title, meeting_type, source_type, is_synthetic, meeting_datetime,
                started_at, ended_at, duration_seconds, timezone, session_status, analysis_status,
                consent_confirmed, devices_json, audio_formats_json, transcription_format_json,
                interim_transcripts_json, timestamp_semantics, session_error, analysis_error,
                storage_error, metrics_json, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(meeting_id) DO UPDATE SET
                title=excluded.title,
                meeting_type=excluded.meeting_type,
                source_type=excluded.source_type,
                is_synthetic=excluded.is_synthetic,
                meeting_datetime=COALESCE(excluded.meeting_datetime, meetings.meeting_datetime),
                started_at=COALESCE(excluded.started_at, meetings.started_at),
                ended_at=COALESCE(excluded.ended_at, meetings.ended_at),
                duration_seconds=COALESCE(excluded.duration_seconds, meetings.duration_seconds),
                timezone=COALESCE(excluded.timezone, meetings.timezone),
                session_status=COALESCE(excluded.session_status, meetings.session_status),
                analysis_status=COALESCE(excluded.analysis_status, meetings.analysis_status),
                consent_confirmed=COALESCE(excluded.consent_confirmed, meetings.consent_confirmed),
                devices_json=excluded.devices_json,
                audio_formats_json=excluded.audio_formats_json,
                transcription_format_json=COALESCE(excluded.transcription_format_json, meetings.transcription_format_json),
                interim_transcripts_json=excluded.interim_transcripts_json,
                timestamp_semantics=COALESCE(excluded.timestamp_semantics, meetings.timestamp_semantics),
                session_error=COALESCE(excluded.session_error, meetings.session_error),
                analysis_error=COALESCE(excluded.analysis_error, meetings.analysis_error),
                storage_error=COALESCE(excluded.storage_error, meetings.storage_error),
                metrics_json=excluded.metrics_json,
                created_at=COALESCE(excluded.created_at, meetings.created_at)""",
            (
                meeting_id,
                title,
                meeting.get("meeting_type"),
                source_type,
                int(bool(meeting.get("is_synthetic", source_type == "synthetic"))),
                meeting.get("meeting_datetime"),
                meeting.get("started_at"),
                meeting.get("ended_at"),
                meeting.get("duration_seconds"),
                meeting.get("timezone"),
                meeting.get("session_status"),
                meeting.get("analysis_status"),
                _bool_int(meeting.get("consent_confirmed")),
                _json(meeting.get("devices"), fallback={}),
                _json(meeting.get("audio_formats"), fallback={}),
                _json(meeting.get("transcription_format"), fallback=None)
                if meeting.get("transcription_format") is not None else None,
                _json(meeting.get("interim_transcripts"), fallback={}),
                meeting.get("timestamp_semantics"),
                meeting.get("session_error"),
                meeting.get("analysis_error"),
                meeting.get("storage_error"),
                _json(meeting.get("metrics"), fallback={}),
                meeting.get("created_at"),
            ),
        )
        segments = meeting.get("transcript_segments")
        if isinstance(segments, list):
            for segment in segments:
                if isinstance(segment, dict):
                    self._upsert_segment(connection, meeting_id, segment)
        analysis = meeting.get("analysis")
        if isinstance(analysis, dict) and analysis:
            self._save_analysis(
                connection,
                meeting_id,
                analysis,
                meeting.get("analysis_model"),
                meeting.get("analysis_created_at"),
                meeting.get("analysis_request_seconds"),
                meeting.get("analysis_token_usage"),
            )

    @staticmethod
    def _upsert_segment(connection: sqlite3.Connection, meeting_id: str, segment: dict[str, Any]) -> None:
        segment_id = segment.get("segment_id")
        source = segment.get("source")
        timestamp = segment.get("timestamp_seconds")
        text = segment.get("text")
        final = segment.get("is_final")
        if not isinstance(segment_id, str) or not segment_id.strip():
            raise MeetingDataError("Transkript segmenti kimliği boş veya eksik.")
        if source not in {"MIC", "SYSTEM"}:
            raise MeetingDataError(f"Transkript segmenti için kaynak geçersiz: {source!r}.")
        if isinstance(timestamp, bool) or not isinstance(timestamp, (int, float)) or timestamp < 0:
            raise MeetingDataError(f"Transkript segmenti zaman damgası geçersiz ({segment_id}).")
        if not isinstance(text, str) or not isinstance(final, bool):
            raise MeetingDataError(f"Transkript segmenti alanları geçersiz ({segment_id}).")
        connection.execute(
            """INSERT INTO transcript_segments
               (meeting_id, segment_id, source, timestamp_seconds, timestamp_semantics, text, is_final)
               VALUES (?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(meeting_id, segment_id) DO UPDATE SET
                 source=excluded.source, timestamp_seconds=excluded.timestamp_seconds,
                 timestamp_semantics=excluded.timestamp_semantics, text=excluded.text,
                 is_final=excluded.is_final""",
            (
                meeting_id, segment_id, source, float(timestamp),
                segment.get("timestamp_semantics"), text, int(final),
            ),
        )

    def _save_analysis(
        self,
        connection: sqlite3.Connection,
        meeting_id: str,
        analysis: dict[str, Any],
        model_name: str | None,
        created_at: str | None,
        request_seconds: float | None,
        token_usage: dict[str, Any] | None,
    ) -> str:
        analysis_json = _json(analysis, fallback={})
        digest = hashlib.sha256(analysis_json.encode("utf-8")).hexdigest()
        analysis_id = uuid5(_ID_NAMESPACE, f"{meeting_id}:analysis:{digest}").hex
        connection.execute(
            """INSERT INTO meeting_analyses
               (analysis_id, meeting_id, created_at, model_name, executive_summary,
                analysis_json, request_seconds, token_usage_json)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(analysis_id) DO UPDATE SET
                 created_at=COALESCE(excluded.created_at, meeting_analyses.created_at),
                 model_name=COALESCE(excluded.model_name, meeting_analyses.model_name),
                 executive_summary=excluded.executive_summary,
                 analysis_json=excluded.analysis_json,
                 request_seconds=COALESCE(excluded.request_seconds, meeting_analyses.request_seconds),
                 token_usage_json=COALESCE(excluded.token_usage_json, meeting_analyses.token_usage_json)""",
            (
                analysis_id,
                meeting_id,
                created_at,
                model_name,
                analysis.get("executive_summary"),
                analysis_json,
                request_seconds,
                _json(token_usage, fallback=None) if token_usage is not None else None,
            ),
        )
        actions = analysis.get("action_items")
        if not isinstance(actions, list):
            actions = []
        connection.execute("UPDATE actions SET is_current = 0 WHERE meeting_id = ?", (meeting_id,))
        for index, action in enumerate(actions):
            if not isinstance(action, dict):
                continue
            title = action.get("action_title")
            if not isinstance(title, str) or not title.strip():
                continue
            action_id = uuid5(_ID_NAMESPACE, f"{meeting_id}:action:{index}").hex
            source_ids = action.get("source_segment_ids")
            if not isinstance(source_ids, list):
                source_ids = []
            source_ids_json = _json(source_ids, fallback=[])
            # Aksiyonlar kullanıcı onayına kadar her zaman taslak kalır.
            connection.execute(
                """INSERT INTO actions
                   (action_id, meeting_id, analysis_id, action_title, description, owner, due_date,
                    status, original_due_date_expression, evidence_quote, requires_confirmation,
                    source_segment_ids_json, is_current)
                   VALUES (?, ?, ?, ?, ?, ?, ?, 'taslak', ?, ?, 1, ?, 1)
                   ON CONFLICT(action_id) DO UPDATE SET
                     analysis_id=excluded.analysis_id, action_title=excluded.action_title,
                     description=excluded.description, owner=excluded.owner, due_date=excluded.due_date,
                     status=CASE WHEN actions.requires_confirmation = 0 THEN actions.status ELSE 'taslak' END,
                     original_due_date_expression=excluded.original_due_date_expression,
                     evidence_quote=excluded.evidence_quote,
                     requires_confirmation=actions.requires_confirmation,
                     source_segment_ids_json=excluded.source_segment_ids_json, is_current=1""",
                (
                    action_id,
                    meeting_id,
                    analysis_id,
                    title,
                    action.get("description") or "",
                    action.get("owner"),
                    action.get("due_date"),
                    action.get("original_due_date_expression"),
                    action.get("evidence_quote") or "",
                    source_ids_json,
                ),
            )
            connection.execute("DELETE FROM action_segment_sources WHERE action_id = ?", (action_id,))
            for segment_id in source_ids:
                if not isinstance(segment_id, str):
                    continue
                exists = connection.execute(
                    "SELECT 1 FROM transcript_segments WHERE meeting_id = ? AND segment_id = ?",
                    (meeting_id, segment_id),
                ).fetchone()
                if exists:
                    connection.execute(
                        "INSERT OR IGNORE INTO action_segment_sources(action_id, meeting_id, segment_id) VALUES (?, ?, ?)",
                        (action_id, meeting_id, segment_id),
                    )
        return analysis_id

    def _record_from_row(self, connection: sqlite3.Connection, row: sqlite3.Row) -> MeetingRecord:
        analyses = connection.execute(
            """SELECT analysis_json FROM meeting_analyses WHERE meeting_id = ?
               ORDER BY created_at DESC, analysis_id DESC LIMIT 1""",
            (row["meeting_id"],),
        ).fetchone()
        segments = connection.execute(
            """SELECT segment_id, source, timestamp_seconds, timestamp_semantics, text, is_final
               FROM transcript_segments WHERE meeting_id = ? ORDER BY timestamp_seconds, segment_id""",
            (row["meeting_id"],),
        ).fetchall()
        started_value = row["started_at"] or row["meeting_datetime"]
        started = _parse_datetime(started_value)
        date_moment = started or _parse_datetime(row["ended_at"])
        return MeetingRecord(
            meeting_id=row["meeting_id"],
            title=row["title"],
            meeting_date=date_moment.date() if date_moment else None,
            meeting_type=row["meeting_type"],
            start_time=started.strftime("%H:%M") if started else None,
            duration=_duration_text(row["duration_seconds"]),
            is_synthetic=bool(row["is_synthetic"]),
            analysis=_load_json(analyses["analysis_json"], {}) if analyses else {},
            meeting_datetime=row["meeting_datetime"],
            started_at=row["started_at"],
            ended_at=row["ended_at"],
            duration_seconds=row["duration_seconds"],
            session_status=row["session_status"],
            analysis_status=row["analysis_status"],
            transcript_segments=tuple(
                {
                    "segment_id": item["segment_id"],
                    "source": item["source"],
                    "timestamp_seconds": item["timestamp_seconds"],
                    "timestamp_semantics": item["timestamp_semantics"],
                    "text": item["text"],
                    "is_final": bool(item["is_final"]),
                }
                for item in segments
            ),
            interim_transcripts=_load_json(row["interim_transcripts_json"], {}),
            analysis_error=row["analysis_error"],
            metrics=_load_json(row["metrics_json"], {}),
        )

    @staticmethod
    def _sort_key(record: MeetingRecord) -> tuple[datetime, str]:
        moment = _parse_datetime(record.started_at or record.meeting_datetime or record.ended_at)
        if moment is None:
            moment = datetime.min.replace(tzinfo=timezone.utc)
        elif moment.tzinfo is None:
            moment = moment.replace(tzinfo=timezone.utc)
        else:
            moment = moment.astimezone(timezone.utc)
        return moment, record.title.casefold()

    def close(self) -> None:
        self.database.close()


__all__ = ["SQLiteMeetingRepository"]
