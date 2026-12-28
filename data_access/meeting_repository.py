"""Toplantı verileri için geçici JSON deposu.

Canlı toplantılar ayrı JSON dosyalarına yazılır. Sentetik analiz raporu salt
okunur kalır ve canlı toplantı kayıtları hiçbir zaman onun üzerine yazılmaz.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
from dataclasses import dataclass
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Protocol


class MeetingDataError(RuntimeError):
    """Toplantı verisi okunamadığında veya saklanamadığında."""


@dataclass(frozen=True)
class MeetingRecord:
    meeting_id: str
    title: str
    meeting_date: date | None
    meeting_type: str | None
    start_time: str | None
    duration: str | None
    is_synthetic: bool
    analysis: dict[str, Any]
    meeting_datetime: str | None = None
    started_at: str | None = None
    ended_at: str | None = None
    duration_seconds: float | None = None
    session_status: str | None = None
    analysis_status: str | None = None
    transcript_segments: tuple[dict[str, Any], ...] = ()
    interim_transcripts: dict[str, dict[str, Any]] | None = None
    analysis_error: str | None = None
    metrics: dict[str, Any] | None = None


class MeetingRepository(Protocol):
    """UI ve servislerin kullanabileceği depolama sözleşmesi."""

    def load_meetings(self) -> list[MeetingRecord]: ...

    def save_meeting(self, meeting: dict[str, Any]) -> Path: ...

    def get_meeting(self, meeting_id: str) -> MeetingRecord | None: ...

    def get_transcript(self, meeting_id: str, *, final_only: bool = True) -> list[dict[str, Any]]: ...

    def search_transcript_segments(
        self,
        meeting_id: str,
        *,
        keyword: str | None = None,
        limit: int = 8,
        include_synthetic: bool = False,
    ) -> list[dict[str, Any]]: ...

    def save_transcript_segment(self, meeting_id: str, segment: dict[str, Any]) -> None: ...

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
    ) -> None: ...

    def update_analysis_status(self, meeting_id: str, status: str, error: str | None = None) -> None: ...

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
    ) -> list[dict[str, Any]]: ...

    def search_actions(
        self,
        *,
        action_id: str | None = None,
        meeting_id: str | None = None,
        title_query: str | None = None,
        status: str | None = None,
        include_synthetic: bool = False,
        limit: int = 20,
    ) -> list[dict[str, Any]]: ...

    def search_meeting_history(
        self,
        *,
        title_query: str | None = None,
        date_from: str | None = None,
        date_to: str | None = None,
        keyword: str | None = None,
        include_synthetic: bool = False,
        limit: int = 10,
    ) -> list[dict[str, Any]]: ...

    def get_action(self, action_id: str, *, include_synthetic: bool = False) -> dict[str, Any] | None: ...

    def get_action_history(
        self, action_id: str, *, include_synthetic: bool = False, limit: int = 20
    ) -> dict[str, Any] | None: ...

    def get_reconciliation_context(
        self, meeting_id: str, *, include_synthetic: bool = False
    ) -> dict[str, Any] | None: ...

    def find_action_candidates(
        self, meeting_id: str, keywords: list[str], *, include_synthetic: bool = False, limit: int = 20
    ) -> list[dict[str, Any]]: ...

    def get_action_reconciliation_run(self, meeting_id: str) -> dict[str, Any] | None: ...

    def start_action_reconciliation_run(
        self, meeting_id: str, content_hash: str, started_at: str, candidate_count: int
    ) -> None: ...

    def finish_action_reconciliation_run(
        self, meeting_id: str, *, status: str, completed_at: str,
        proposal_count: int, error_code: str | None = None
    ) -> None: ...

    def save_action_update_proposals(
        self, meeting_id: str, proposals: list[dict[str, Any]], *, include_synthetic: bool = False
    ) -> int: ...

    def list_action_update_proposals(
        self, *, status: str | None = "pending", include_synthetic: bool = False, limit: int = 50
    ) -> list[dict[str, Any]]: ...

    def approve_action_update_proposal(self, proposal_id: str) -> str: ...

    def reject_action_update_proposal(self, proposal_id: str) -> bool: ...

    def list_action_meeting_links(self, action_id: str, *, limit: int = 20) -> list[dict[str, Any]]: ...

    def list_action_status_history(self, action_id: str, *, limit: int = 20) -> list[dict[str, Any]]: ...

    def list_action_reconciliation_runs(
        self, *, include_synthetic: bool = False, limit: int = 10
    ) -> list[dict[str, Any]]: ...

    def get_reporting_snapshot(
        self, *, include_synthetic: bool = False
    ) -> dict[str, list[dict[str, Any]]]: ...

    def start_agent_run(self, run_id: str, model_name: str, started_at: str) -> None: ...

    def record_agent_tool_event(
        self,
        run_id: str,
        tool_name: str,
        duration_ms: float,
        *,
        success: bool,
        error_code: str | None = None,
    ) -> None: ...

    def finish_agent_run(
        self,
        run_id: str,
        *,
        status: str,
        completed_at: str,
        request_count: int,
        token_usage: dict[str, int] | None,
        error_code: str | None = None,
    ) -> None: ...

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
    ) -> None: ...


def _parse_datetime(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def _duration_text(seconds: Any) -> str | None:
    if isinstance(seconds, bool) or not isinstance(seconds, (int, float)) or seconds < 0:
        return None
    total = int(seconds)
    hours, remainder = divmod(total, 3600)
    minutes, seconds_part = divmod(remainder, 60)
    return f"{hours:02d}:{minutes:02d}:{seconds_part:02d}" if hours else f"{minutes:02d}:{seconds_part:02d}"


class JsonMeetingRepository:
    """Analiz fixture'ını ve toplantı başına kayıtları JSON olarak yönetir."""

    _MEETING_ID_PATTERN = re.compile(r"^[a-f0-9]{32}$")

    def __init__(
        self,
        report_path: Path | None = None,
        meetings_dir: Path | None = None,
    ) -> None:
        project_root = Path(__file__).resolve().parents[1]
        self.report_path = report_path or (
            project_root / "reports" / "test_analysis" / "meeting_analysis.json"
        )
        self.meetings_dir = meetings_dir or project_root / "reports" / "meetings"

    def load_meetings(self) -> list[MeetingRecord]:
        records: list[MeetingRecord] = []
        if self.report_path.is_file():
            payload = self._read_json(self.report_path)
            if not isinstance(payload, dict):
                raise MeetingDataError("Sentetik analiz JSON kök değeri nesne olmalıdır.")
            for key in (
                "key_topics", "decisions", "action_items", "completed_work", "risks",
                "blockers", "open_questions", "transcription_warnings",
            ):
                if key in payload and not isinstance(payload[key], list):
                    raise MeetingDataError(f"Analiz dosyasındaki '{key}' alanı liste olmalıdır.")
            title = payload.get("meeting_title")
            if not isinstance(title, str) or not title.strip():
                title = "Başlıksız analiz toplantısı"
            records.append(
                MeetingRecord(
                    meeting_id="synthetic-analysis-20261203",
                    title=title,
                    meeting_date=None,
                    meeting_type=None,
                    start_time=None,
                    duration=None,
                    is_synthetic=True,
                    analysis=payload,
                    session_status="sentetik analiz",
                    analysis_status="sentetik fixture",
                )
            )

        if self.meetings_dir.is_dir():
            for path in self.meetings_dir.glob("meeting_*.json"):
                payload = self._read_json(path)
                if not isinstance(payload, dict):
                    raise MeetingDataError(f"Toplantı JSON kök değeri nesne olmalıdır: {path.name}")
                records.append(self._record_from_payload(payload, path))

        return sorted(records, key=self._sort_key, reverse=True)

    def save_meeting(self, meeting: dict[str, Any]) -> Path:
        meeting_id = meeting.get("meeting_id")
        if not isinstance(meeting_id, str) or not self._MEETING_ID_PATTERN.fullmatch(meeting_id):
            raise MeetingDataError("Toplantı kimliği beklenen UUID biçiminde değil.")
        self.meetings_dir.mkdir(parents=True, exist_ok=True)
        destination = self.meetings_dir / f"meeting_{meeting_id}.json"
        temporary_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                newline="\n",
                dir=self.meetings_dir,
                prefix=f".{meeting_id}_",
                suffix=".tmp",
                delete=False,
            ) as handle:
                temporary_path = Path(handle.name)
                json.dump(meeting, handle, ensure_ascii=False, indent=2, allow_nan=False)
                handle.write("\n")
                handle.flush()
                os.fsync(handle.fileno())
            temporary_path.replace(destination)
            return destination
        except (OSError, TypeError, ValueError) as exc:
            raise MeetingDataError(
                f"Toplantı yerel JSON dosyasına kaydedilemedi ({type(exc).__name__})."
            ) from None
        finally:
            if temporary_path is not None and temporary_path.exists():
                try:
                    temporary_path.unlink()
                except OSError:
                    pass

    @staticmethod
    def _read_json(path: Path) -> Any:
        try:
            with path.open("r", encoding="utf-8") as handle:
                return json.load(handle)
        except (OSError, UnicodeError, json.JSONDecodeError) as exc:
            raise MeetingDataError(
                f"Toplantı JSON dosyası okunamadı ({path.name}, {type(exc).__name__})."
            ) from None

    @staticmethod
    def _record_from_payload(payload: dict[str, Any], path: Path) -> MeetingRecord:
        meeting_id = payload.get("meeting_id")
        title = payload.get("meeting_title")
        if not isinstance(meeting_id, str) or not isinstance(title, str):
            raise MeetingDataError(f"Toplantı kimliği veya başlığı geçersiz: {path.name}")

        started_at = payload.get("started_at")
        meeting_datetime = payload.get("meeting_datetime") or started_at
        started = _parse_datetime(started_at or meeting_datetime)
        sort_moment = started or _parse_datetime(payload.get("ended_at"))
        meeting_date = sort_moment.date() if sort_moment else None
        start_time = started.strftime("%H:%M") if started else None
        duration_seconds = payload.get("duration_seconds")
        segments = payload.get("transcript_segments")
        if not isinstance(segments, list):
            segments = []
        interim = payload.get("interim_transcripts")
        if not isinstance(interim, dict):
            interim = {}
        analysis = payload.get("analysis")
        if not isinstance(analysis, dict):
            analysis = {}

        return MeetingRecord(
            meeting_id=meeting_id,
            title=title,
            meeting_date=meeting_date,
            meeting_type=payload.get("meeting_type"),
            start_time=start_time,
            duration=_duration_text(duration_seconds),
            is_synthetic=False,
            analysis=analysis,
            meeting_datetime=meeting_datetime if isinstance(meeting_datetime, str) else None,
            started_at=started_at if isinstance(started_at, str) else None,
            ended_at=payload.get("ended_at") if isinstance(payload.get("ended_at"), str) else None,
            duration_seconds=duration_seconds if isinstance(duration_seconds, (int, float)) else None,
            session_status=payload.get("session_status") if isinstance(payload.get("session_status"), str) else None,
            analysis_status=payload.get("analysis_status") if isinstance(payload.get("analysis_status"), str) else None,
            transcript_segments=tuple(item for item in segments if isinstance(item, dict)),
            interim_transcripts={
                str(key): value for key, value in interim.items() if isinstance(value, dict)
            },
            analysis_error=payload.get("analysis_error") if isinstance(payload.get("analysis_error"), str) else None,
            metrics=payload.get("metrics") if isinstance(payload.get("metrics"), dict) else None,
        )

    @staticmethod
    def _sort_key(record: MeetingRecord) -> tuple[datetime, str]:
        moment = _parse_datetime(record.started_at or record.meeting_datetime or record.ended_at)
        if moment is None and record.meeting_date is not None:
            moment = datetime.combine(record.meeting_date, datetime.min.time(), tzinfo=timezone.utc)
        elif moment is None:
            moment = datetime.min.replace(tzinfo=timezone.utc)
        elif moment.tzinfo is None:
            moment = moment.replace(tzinfo=timezone.utc)
        else:
            moment = moment.astimezone(timezone.utc)
        return moment, record.title.casefold()
