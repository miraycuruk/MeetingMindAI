"""Deterministic, source-referenced reports and safe CSV/HTML/PDF export."""

from __future__ import annotations

import csv
import html
import json
import re
from collections import Counter
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from data_access.meeting_repository import MeetingDataError, MeetingRepository


_STATUS_BUCKETS = {
    "taslak": "draft",
    "draft": "draft",
    "planlandı": "todo",
    "planlandi": "todo",
    "planned": "todo",
    "todo": "todo",
    "devam ediyor": "in_progress",
    "in_progress": "in_progress",
    "engellendi": "blocked",
    "blocked": "blocked",
    "tamamlandı": "completed",
    "tamamlandi": "completed",
    "completed": "completed",
    "done": "completed",
    "iptal edildi": "cancelled",
    "cancelled": "cancelled",
    "canceled": "cancelled",
}
_STATUS_LABELS = {
    "draft": "Taslak",
    "todo": "Yapılacak",
    "in_progress": "Devam ediyor",
    "blocked": "Engellendi",
    "completed": "Tamamlandı",
    "cancelled": "İptal edildi",
    "unknown": "Bilinmiyor",
}
_COMPLETED_BUCKETS = {"completed", "cancelled"}


def _compact_report_actions(items: Any) -> list[dict[str, Any]]:
    if not isinstance(items, list):
        return []
    fields = (
        "action_id", "action_title", "description", "owner", "due_date", "status",
        "requires_confirmation", "meeting_id", "meeting_title", "source_meeting_ids",
    )
    return [
        {key: item.get(key) for key in fields if key in item}
        for item in items[:40] if isinstance(item, dict)
    ]


class ReportingError(ValueError):
    """Rapor filtresi veya rapor verisi geçersiz olduğunda kullanılır."""


def _timezone() -> timezone | ZoneInfo:
    try:
        return ZoneInfo("Europe/Istanbul")
    except ZoneInfoNotFoundError:
        return timezone(timedelta(hours=3), name="Europe/Istanbul")


def _now() -> datetime:
    return datetime.now(_timezone())


def _parse_date(value: date | str | None, name: str) -> date | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if not isinstance(value, str):
        raise ReportingError(f"{name} geçerli bir tarih olmalı.")
    try:
        parsed = date.fromisoformat(value)
    except ValueError:
        raise ReportingError(f"{name} YYYY-MM-DD biçiminde olmalı.") from None
    if parsed.isoformat() != value:
        raise ReportingError(f"{name} YYYY-MM-DD biçiminde olmalı.")
    return parsed


def _local_datetime(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    zone = _timezone()
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=zone)
    return parsed.astimezone(zone)


def _local_date(value: Any) -> date | None:
    parsed = _local_datetime(value)
    return parsed.date() if parsed else None


def _status_bucket(value: Any) -> str:
    return _STATUS_BUCKETS.get(str(value or "").strip().casefold(), "unknown")


def format_duration(value: Any) -> str:
    """Saniyeyi kullanıcıya okunur dakika/saniye biçimine çevirir."""
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0:
        return "Belirtilmedi"
    seconds = int(round(value))
    minutes, remainder = divmod(seconds, 60)
    if minutes and remainder:
        return f"{minutes} dk {remainder} sn"
    if minutes:
        return f"{minutes} dk"
    return f"{remainder} sn"


def format_date(value: Any, *, include_time: bool = False) -> str:
    parsed = _local_datetime(value)
    if parsed:
        return parsed.strftime("%d.%m.%Y %H:%M" if include_time else "%d.%m.%Y")
    if isinstance(value, str):
        try:
            return date.fromisoformat(value[:10]).strftime("%d.%m.%Y")
        except ValueError:
            return value
    return "Belirtilmedi"


def format_owner(value: Any) -> str:
    return "Ben" if str(value or "").strip().upper() == "SELF" else str(value or "Belirtilmedi")


def format_status(value: Any) -> str:
    return _STATUS_LABELS.get(_status_bucket(value), "Bilinmiyor")


def _json_list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def _canonical_groups(
    actions: list[dict[str, Any]], links: list[dict[str, Any]]
) -> list[list[dict[str, Any]]]:
    by_id = {str(item["action_id"]): item for item in actions if item.get("action_id")}
    parent = {action_id: action_id for action_id in by_id}

    def find(value: str) -> str:
        while parent[value] != value:
            parent[value] = parent[parent[value]]
            value = parent[value]
        return value

    for link in links:
        # Yalnızca "repeated" aynı işi iki kayıtta temsil eder. "completed"
        # gibi ilerleme bağlantıları ayrı aksiyonların kimliğini birleştirmez.
        if str(link.get("relation_type") or "").casefold() != "repeated":
            continue
        left, right = str(link.get("action_id") or ""), str(link.get("related_action_id") or "")
        if left in parent and right in parent:
            root_left, root_right = find(left), find(right)
            if root_left != root_right:
                # Bağlantı yalnızca daha önce kullanıcı tarafından onaylandıysa mevcuttur.
                parent[root_right] = root_left
    groups: dict[str, list[dict[str, Any]]] = {}
    for action_id, action in by_id.items():
        groups.setdefault(find(action_id), []).append(action)
    return list(groups.values())


def _group_key(group: list[dict[str, Any]]) -> str:
    return min(str(item.get("action_id", "")) for item in group)


def _latest_status_time(action: dict[str, Any], history: list[dict[str, Any]]) -> str:
    values = [
        str(item.get("changed_at", ""))
        for item in history
        if item.get("action_id") == action.get("action_id")
    ]
    return max(values, default=str(action.get("meeting_started_at") or ""))


class ReportingService:
    """SQLite-backed deterministic reports; no writes and no implicit AI requests."""

    def __init__(self, repository: MeetingRepository) -> None:
        self.repository = repository

    def build_report(
        self,
        report_type: str,
        *,
        start_date: date | str | None = None,
        end_date: date | str | None = None,
        meeting_id: str | None = None,
        action_status: str | None = None,
        include_synthetic: bool = False,
    ) -> dict[str, Any]:
        if report_type not in {"daily", "weekly", "custom", "meeting", "action_status"}:
            raise ReportingError("Rapor türü geçersiz.")
        today = _now().date()
        start = _parse_date(start_date, "Başlangıç tarihi")
        end = _parse_date(end_date, "Bitiş tarihi")
        if report_type == "daily":
            chosen = start or end or today
            start = end = chosen
        elif report_type == "weekly":
            if start is None and end is None:
                anchor = today
                start = anchor - timedelta(days=anchor.weekday())
                end = start + timedelta(days=6)
            elif start is None or end is None:
                anchor = start or end or today
                start = anchor - timedelta(days=anchor.weekday())
                end = start + timedelta(days=6)
        elif report_type == "custom" and (start is None or end is None):
            raise ReportingError("Özel rapor için başlangıç ve bitiş tarihlerini seçin.")
        elif report_type == "meeting" and not meeting_id:
            raise ReportingError("Tek toplantı raporu için toplantı seçin.")
        if start and end and end < start:
            raise ReportingError("Bitiş tarihi başlangıç tarihinden önce olamaz.")

        snapshot = self.repository.get_reporting_snapshot(include_synthetic=include_synthetic)
        meetings_all = snapshot["meetings"]
        if report_type == "meeting":
            matching = [item for item in meetings_all if item.get("meeting_id") == meeting_id]
            if not matching:
                raise ReportingError("Seçilen toplantı bulunamadı veya sentetik kayıtlar hariç tutuldu.")
            selected_meetings = matching
            selected_date = _local_date(matching[0].get("started_at") or matching[0].get("meeting_datetime"))
            start = end = selected_date
        elif report_type == "action_status":
            selected_meetings = []
        else:
            selected_meetings = [
                item for item in meetings_all
                if (meeting_date := _local_date(item.get("started_at") or item.get("meeting_datetime") or item.get("ended_at")))
                is not None and start is not None and end is not None and start <= meeting_date <= end
            ]

        meeting_by_id = {str(item["meeting_id"]): item for item in meetings_all}
        selected_ids = {str(item["meeting_id"]) for item in selected_meetings}
        action_source_ids = set(selected_ids)
        all_actions = snapshot["actions"]
        all_links = snapshot["links"]
        if report_type == "meeting":
            action_source_ids.update(
                str(link.get("action_id")) for link in all_links if str(link.get("meeting_id")) in selected_ids
            )
            action_source_ids.update(
                str(link.get("related_action_id")) for link in all_links if str(link.get("meeting_id")) in selected_ids
            )

        actions_for_groups = all_actions
        if report_type == "meeting":
            actions_for_groups = [item for item in all_actions if str(item.get("action_id")) in action_source_ids]
        groups = _canonical_groups(actions_for_groups, all_links)
        history = snapshot["history"]
        range_completed: dict[str, dict[str, Any]] = {}
        for event in history:
            event_date = _local_date(event.get("changed_at"))
            if (
                start is None or end is None or event_date is None
                or not start <= event_date <= end or _status_bucket(event.get("new_status")) != "completed"
            ):
                continue
            group = next((group for group in groups if any(a.get("action_id") == event.get("action_id") for a in group)), None)
            if not group:
                continue
            key = _group_key(group)
            action = next((item for item in group if item.get("action_id") == event.get("action_id")), group[0])
            range_completed.setdefault(key, {
                "action_id": str(action.get("action_id", "")),
                "action_title": str(action.get("action_title") or "Aksiyon"),
                "meeting_id": str(action.get("meeting_id", "")),
                "meeting_title": str(action.get("meeting_title") or "Toplantı"),
                "changed_at": event.get("changed_at"),
                "source_meeting_ids": sorted({str(x.get("meeting_id", "")) for x in group}),
            })

        report_groups: list[dict[str, Any]] = []
        for group in groups:
            ordered = sorted(
                group,
                key=lambda item: (
                    bool(item.get("requires_confirmation")),
                    -int(_latest_status_time(item, history).replace("-", "").replace(":", "").replace("+", "")[:14].replace("T", "") or "0")
                    if _latest_status_time(item, history)[:4].isdigit() else 0,
                ),
            )
            representative = ordered[0]
            origin_dates = [
                _local_date(meeting_by_id.get(str(item.get("meeting_id")), {}).get("started_at"))
                for item in group
            ]
            origin_dates = [value for value in origin_dates if value is not None]
            origin_date = min(origin_dates) if origin_dates else None
            related_ids = set(str(item.get("meeting_id", "")) for item in group)
            related_ids.update(
                str(link.get("meeting_id", "")) for link in all_links
                if str(link.get("action_id")) in {str(a.get("action_id")) for a in group}
                or str(link.get("related_action_id")) in {str(a.get("action_id")) for a in group}
            )
            status = _status_bucket(representative.get("status"))
            item = {
                "action_id": str(representative.get("action_id", "")),
                "group_id": _group_key(group),
                "action_title": str(representative.get("action_title") or "Aksiyon"),
                "description": str(representative.get("description") or ""),
                "owner": representative.get("owner"),
                "due_date": representative.get("due_date"),
                "status": str(representative.get("status") or ""),
                "status_bucket": status,
                "requires_confirmation": all(bool(value.get("requires_confirmation")) for value in group),
                "origin_date": origin_date.isoformat() if origin_date else None,
                "meeting_id": str(representative.get("meeting_id", "")),
                "meeting_title": str(representative.get("meeting_title") or "Toplantı"),
                "source_meeting_ids": sorted(value for value in related_ids if value),
                "source_segment_ids": sorted({
                    str(segment_id)
                    for value in group
                    for segment_id in value.get("source_segment_ids", [])
                    if isinstance(segment_id, str)
                }),
            }
            item["new_in_period"] = bool(
                origin_date and start and end and start <= origin_date <= end
            )
            item["completed_in_period"] = _group_key(group) in range_completed
            item["latest_history_at"] = max(
                (_latest_status_time(value, history) for value in group), default=""
            )
            report_groups.append(item)

        if report_type == "action_status" and action_status:
            target_bucket = _status_bucket(action_status)
            report_groups = [item for item in report_groups if item["status_bucket"] == target_bucket]

        new_groups = [item for item in report_groups if item.get("new_in_period")]
        completed_groups = [item for item in report_groups if item.get("completed_in_period")]
        carryover_groups = [
            item for item in report_groups
            if start and item.get("origin_date") and item["origin_date"] < start.isoformat()
            and item["status_bucket"] not in _COMPLETED_BUCKETS
        ]
        if report_type in {"daily", "weekly", "custom"}:
            scoped_by_key = {
                item["group_id"]: item
                for item in (*new_groups, *completed_groups, *carryover_groups)
            }
            scoped_groups = list(scoped_by_key.values())
        else:
            scoped_groups = report_groups
        current_status_counts = Counter(item["status_bucket"] for item in scoped_groups)
        today_text = today.isoformat()
        overdue = [
            item for item in scoped_groups
            if item.get("due_date")
            and str(item["due_date"]) < today_text
            and item["status_bucket"] not in _COMPLETED_BUCKETS
            and not item.get("requires_confirmation")
        ]
        pending_drafts = [
            item for item in scoped_groups
            if item.get("requires_confirmation") or item["status_bucket"] == "draft"
        ]
        overdue_pending_drafts = [
            item for item in pending_drafts
            if item.get("due_date") and str(item["due_date"]) < today_text
        ]
        ongoing = [
            item for item in scoped_groups
            if item["status_bucket"] in {"todo", "in_progress", "blocked"}
            and not item.get("requires_confirmation")
        ]

        decisions = self._insights(selected_meetings, "decisions")
        completed_work = self._insights(selected_meetings, "completed_work")
        risks = self._insights(selected_meetings, "risks")
        blockers = self._insights(selected_meetings, "blockers")
        known_durations = [
            float(item["duration_seconds"])
            for item in selected_meetings
            if isinstance(item.get("duration_seconds"), (int, float))
            and not isinstance(item.get("duration_seconds"), bool)
            and float(item["duration_seconds"]) >= 0
        ]
        completed_without_date = [
            item for item in scoped_groups
            if item["status_bucket"] == "completed"
            and not item.get("completed_in_period")
            and item.get("new_in_period")
        ]
        current_state_only = bool(end and end < today)
        metrics = {
            "meeting_count": len(selected_meetings),
            "total_meeting_duration_seconds": sum(known_durations) if known_durations else None,
            "meeting_duration_known_count": len(known_durations),
            "meeting_duration_missing_count": len(selected_meetings) - len(known_durations),
            "new_action_count": len(new_groups),
            "completed_action_count_in_period": len(completed_groups),
            "carryover_open_action_count": len(carryover_groups),
            "completed_date_unknown_count": len(completed_without_date),
            "current_in_progress_action_count": current_status_counts.get("in_progress", 0),
            "current_blocked_action_count": current_status_counts.get("blocked", 0),
            "current_todo_action_count": current_status_counts.get("todo", 0),
            "current_completed_action_count": current_status_counts.get("completed", 0),
            "current_overdue_action_count": len(overdue),
            "current_pending_draft_count": len(pending_drafts),
            "overdue_pending_draft_count": len(overdue_pending_drafts),
            "decision_count": len(decisions),
            "completed_work_count": len(completed_work),
            "risk_count": len(risks),
            "blocker_count": len(blockers),
        }
        meetings = [self._meeting_summary(item) for item in selected_meetings]
        report = {
            "report_type": report_type,
            "title": self._title(report_type, start, end, meeting_id, action_status),
            "generated_at": _now().isoformat(),
            "timezone": "Europe/Istanbul",
            "date_range": {"start": start.isoformat() if start else None, "end": end.isoformat() if end else None},
            "include_synthetic": bool(include_synthetic),
            "metrics": metrics,
            "current_status_distribution": {
                _STATUS_LABELS.get(key, key): count for key, count in current_status_counts.items()
            },
            "historical_status": {
                "available": not current_state_only,
                "is_current_snapshot": current_state_only,
                "message": (
                    "Bu geçmiş tarih aralığının sonundaki durum action_history verisiyle kesin hesaplanamıyor. "
                    "Gösterilen durum dağılımı rapor oluşturulduğu andaki mevcut durumdur."
                    if current_state_only else
                    "Durum dağılımı rapor oluşturulduğu andaki mevcut aksiyon durumudur; dönem sonu tahmini değildir."
                ),
            },
            "meetings": meetings,
            "decisions": decisions,
            "completed_work": completed_work,
            "risks": risks,
            "blockers": blockers,
            "new_actions": new_groups,
            "period_completed_actions": [
                range_completed[item["group_id"]] for item in completed_groups
                if item["group_id"] in range_completed
            ],
            "carryover_open_actions": carryover_groups,
            "ongoing_work": ongoing,
            "overdue_actions": overdue,
            "pending_drafts": pending_drafts,
            "overdue_pending_drafts": overdue_pending_drafts,
            "actions": scoped_groups,
            "ai_evaluation": None,
        }
        return report

    @staticmethod
    def _insights(meetings: list[dict[str, Any]], key: str) -> list[dict[str, Any]]:
        result = []
        for meeting in meetings:
            analysis = meeting.get("analysis") if isinstance(meeting.get("analysis"), dict) else {}
            for item in _json_list(analysis.get(key)):
                if not isinstance(item, dict):
                    continue
                result.append({
                    "title": str(item.get("title") or "")[:200],
                    "description": str(item.get("description") or "")[:900],
                    "meeting_id": str(meeting.get("meeting_id", "")),
                    "meeting_title": str(meeting.get("title") or "Toplantı"),
                    "meeting_date": _local_date(meeting.get("started_at") or meeting.get("meeting_datetime" )).isoformat()
                    if _local_date(meeting.get("started_at") or meeting.get("meeting_datetime")) else None,
                    "source_segment_ids": [
                        str(segment_id) for segment_id in _json_list(item.get("source_segment_ids"))[:8]
                    ],
                })
        return result

    @staticmethod
    def _meeting_summary(item: dict[str, Any]) -> dict[str, Any]:
        moment = _local_datetime(item.get("started_at") or item.get("meeting_datetime"))
        analysis = item.get("analysis") if isinstance(item.get("analysis"), dict) else {}
        duration = item.get("duration_seconds")
        return {
            "meeting_id": str(item.get("meeting_id", "")),
            "title": str(item.get("title") or "Toplantı"),
            "date": moment.date().isoformat() if moment else None,
            "started_at": moment.isoformat() if moment else None,
            "duration_seconds": float(duration) if isinstance(duration, (int, float)) and not isinstance(duration, bool) else None,
            "source_type": str(item.get("source_type", "live")),
            "executive_summary": str(analysis.get("executive_summary") or "")[:1200],
        }

    @staticmethod
    def _title(report_type: str, start: date | None, end: date | None, meeting_id: str | None, status: str | None) -> str:
        if report_type == "meeting":
            return "Toplantı raporu"
        if report_type == "action_status":
            return f"Aksiyon durum raporu · {_STATUS_LABELS.get(_status_bucket(status), 'Tüm durumlar')}" if status else "Aksiyon durum raporu"
        if start and end and start == end:
            return f"Günlük toplantı raporu · {start.strftime('%d.%m.%Y')}"
        kind = "Haftalık" if report_type == "weekly" else "Dönem"
        return f"{kind} raporu · {start.strftime('%d.%m.%Y') if start else ''} – {end.strftime('%d.%m.%Y') if end else ''}"

    @staticmethod
    def ai_context(report: dict[str, Any]) -> dict[str, Any]:
        """Model için sınırlı, transkript içermeyen ve metrikleri koruyan bağlam."""
        return {
            "title": report.get("title"),
            "date_range": report.get("date_range"),
            "metrics": report.get("metrics"),
            "meetings": [
                {key: item.get(key) for key in ("meeting_id", "title", "date", "executive_summary")}
                for item in report.get("meetings", [])[:40]
            ],
            "decisions": [
                {key: item.get(key) for key in ("title", "description", "meeting_id", "meeting_title", "source_segment_ids")}
                for item in report.get("decisions", [])[:40]
            ],
            "completed_work": [
                {key: item.get(key) for key in ("title", "description", "meeting_id", "meeting_title", "source_segment_ids")}
                for item in report.get("completed_work", [])[:40]
            ],
            "risks": [
                {key: item.get(key) for key in ("title", "description", "meeting_id", "meeting_title", "source_segment_ids")}
                for item in report.get("risks", [])[:30]
            ],
            "blockers": [
                {key: item.get(key) for key in ("title", "description", "meeting_id", "meeting_title", "source_segment_ids")}
                for item in report.get("blockers", [])[:30]
            ],
            "ongoing_work": [
                {key: item.get(key) for key in ("action_id", "action_title", "description", "owner", "due_date", "status", "meeting_id", "source_meeting_ids")}
                for item in report.get("ongoing_work", [])[:40]
            ],
            "overdue_actions": [
                {key: item.get(key) for key in ("action_id", "action_title", "owner", "due_date", "meeting_id", "source_meeting_ids")}
                for item in report.get("overdue_actions", [])[:40]
            ],
            "period_completed_actions": report.get("period_completed_actions", [])[:40],
            "new_actions": _compact_report_actions(report.get("new_actions", [])),
            "carryover_open_actions": _compact_report_actions(report.get("carryover_open_actions", [])),
            "pending_drafts": _compact_report_actions(report.get("pending_drafts", [])),
            "overdue_pending_drafts": _compact_report_actions(report.get("overdue_pending_drafts", [])),
        }

    @classmethod
    def export_report(cls, report: dict[str, Any], file_format: str, destination: str | Path) -> Path:
        path = Path(destination)
        if file_format not in {"csv", "html", "pdf"}:
            raise ReportingError("Dışa aktarma biçimi desteklenmiyor.")
        if file_format == "csv":
            cls._export_csv(report, path)
        elif file_format == "html":
            path.write_text(cls.to_html(report), encoding="utf-8", newline="\n")
        else:
            cls._export_pdf(report, path)
        if not path.is_file() or path.stat().st_size <= 0:
            raise ReportingError("Dışa aktarma dosyası oluşturulamadı veya boş oluştu.")
        if file_format == "pdf":
            with path.open("rb") as handle:
                if not handle.read(5).startswith(b"%PDF-"):
                    raise ReportingError("PDF çıktısı geçerli PDF başlığı içermiyor.")
        return path

    @classmethod
    def _export_csv(cls, report: dict[str, Any], path: Path) -> None:
        with path.open("w", encoding="utf-8-sig", newline="") as handle:
            writer = csv.writer(handle, dialect="excel")
            writer.writerow(("Kayıt türü", "Başlık", "Açıklama", "Sorumlu", "Durum", "Termin / tarih", "Toplantı", "Kaynak", "Değer"))
            for key, value in report.get("metrics", {}).items():
                labels = {
                    "meeting_count": "Toplantı sayısı",
                    "total_meeting_duration_seconds": "Toplam toplantı süresi",
                    "meeting_duration_known_count": "Süresi bilinen toplantı",
                    "meeting_duration_missing_count": "Süresi bilinmeyen toplantı",
                    "new_action_count": "Dönemde oluşturulan aksiyon",
                    "completed_action_count_in_period": "Dönem içinde tamamlanan aksiyon",
                    "carryover_open_action_count": "Önceki dönemden devreden açık aksiyon",
                    "completed_date_unknown_count": "Tamamlanma tarihi bilinmeyen aksiyon",
                    "current_in_progress_action_count": "Şu an devam eden aksiyon",
                    "current_blocked_action_count": "Şu an engellenen aksiyon",
                    "current_todo_action_count": "Şu an yapılacak aksiyon",
                    "current_completed_action_count": "Şu an tamamlanan aksiyon",
                    "current_overdue_action_count": "Şu an geciken aksiyon",
                    "current_pending_draft_count": "Onay bekleyen taslak",
                    "overdue_pending_draft_count": "Termin geçmiş, onay bekleyen taslak",
                    "decision_count": "Karar sayısı",
                    "completed_work_count": "Tamamlanan çalışma sayısı",
                    "risk_count": "Risk sayısı",
                    "blocker_count": "Engel sayısı",
                }
                metric_value = format_duration(value) if key == "total_meeting_duration_seconds" else value
                writer.writerow(("Metrik", labels.get(key, key.replace("_", " ").capitalize()), "", "", "", "", "", "", cls._csv_safe(metric_value)))
            for meeting in report.get("meetings", []):
                writer.writerow((
                    "Toplantı", cls._csv_safe(meeting.get("title")),
                    cls._csv_safe(meeting.get("executive_summary")), "", "", "",
                    format_date(meeting.get("date")), "",
                    format_duration(meeting.get("duration_seconds")),
                ))
            export_sections = [
                ("Dönemde oluşturulan aksiyon", "new_actions"),
                ("Dönemde tamamlanan aksiyon", "period_completed_actions"),
                ("Önceki dönemden devreden açık aksiyon", "carryover_open_actions"),
                ("Onaylı geciken aksiyon", "overdue_actions"),
                ("Termin geçmiş, onay bekleyen taslak", "overdue_pending_drafts"),
                ("Onay bekleyen taslak", "pending_drafts"),
            ]
            if report.get("report_type") not in {"daily", "weekly", "custom"}:
                export_sections.insert(0, ("Aksiyon", "actions"))
            for kind, key in export_sections:
                for item in report.get(key, []):
                    if key == "pending_drafts" and item in report.get("overdue_pending_drafts", []):
                        continue
                    event_date = item.get("changed_at") if kind == "Dönemde tamamlanan aksiyon" else item.get("due_date")
                    status_text = "Dönem içinde tamamlandı" if kind == "Dönemde tamamlanan aksiyon" else format_status(item.get("status"))
                    writer.writerow((
                        kind,
                        cls._csv_safe(item.get("action_title")),
                        cls._csv_safe(item.get("description")),
                        cls._csv_safe(format_owner(item.get("owner"))),
                        cls._csv_safe(status_text),
                        format_date(event_date, include_time=kind == "Dönemde tamamlanan aksiyon"),
                        cls._csv_safe(item.get("meeting_title")),
                        "",
                        "",
                    ))
            for kind, key in (("Karar", "decisions"), ("Tamamlanan çalışma", "completed_work"), ("Risk", "risks"), ("Engel", "blockers")):
                for item in report.get(key, []):
                    writer.writerow((
                        kind, cls._csv_safe(item.get("title")), cls._csv_safe(item.get("description")),
                        "", "", "", cls._csv_safe(item.get("meeting_title")),
                        "", "",
                    ))

    @staticmethod
    def _csv_safe(value: Any) -> Any:
        if not isinstance(value, str):
            return value
        if re.match(r"^[\s]*[=+\-@\t\r]", value):
            return "'" + value
        return value

    @classmethod
    def to_html(cls, report: dict[str, Any]) -> str:
        def esc(value: Any) -> str:
            return html.escape(str(value if value is not None else "Belirtilmedi"), quote=True)

        metric_labels = {
            "meeting_count": "Toplantı sayısı",
            "total_meeting_duration_seconds": "Toplam toplantı süresi",
            "meeting_duration_known_count": "Süresi bilinen toplantı",
            "meeting_duration_missing_count": "Süresi bilinmeyen toplantı",
            "new_action_count": "Dönemde oluşturulan aksiyon",
            "completed_action_count_in_period": "Dönem içinde tamamlanan aksiyon",
            "carryover_open_action_count": "Önceki dönemden devreden açık aksiyon",
            "completed_date_unknown_count": "Tamamlanma tarihi bilinmeyen aksiyon",
            "current_in_progress_action_count": "Şu an devam eden aksiyon",
            "current_blocked_action_count": "Şu an engellenen aksiyon",
            "current_todo_action_count": "Şu an yapılacak aksiyon",
            "current_completed_action_count": "Şu an tamamlanan aksiyon",
            "current_overdue_action_count": "Şu an geciken aksiyon",
            "current_pending_draft_count": "Onay bekleyen taslak",
            "overdue_pending_draft_count": "Termin geçmiş, onay bekleyen taslak",
            "decision_count": "Karar sayısı",
            "completed_work_count": "Tamamlanan çalışma sayısı",
            "risk_count": "Risk sayısı",
            "blocker_count": "Engel sayısı",
        }
        metrics = "".join(
            f"<tr><th>{esc(metric_labels.get(key, key.replace('_', ' ').capitalize()))}</th><td>{esc(format_duration(value) if key == 'total_meeting_duration_seconds' else value)}</td></tr>"
            for key, value in report.get("metrics", {}).items()
        )
        status_distribution = "".join(
            f"<li>{esc(status)}: {esc(count)}</li>"
            for status, count in report.get("current_status_distribution", {}).items()
        ) or "<li>Kayıt bulunamadı.</li>"

        def items_table(
            title: str, key: str, fields: tuple[str, ...], items: list[dict[str, Any]] | None = None
        ) -> str:
            rows = []
            for item in report.get(key, []) if items is None else items:
                detail_parts = []
                for field, field_key in fields:
                    value = item.get(field_key)
                    if field_key in {"date", "due_date", "meeting_date"} or field_key == "changed_at":
                        value = format_date(value, include_time=field_key == "changed_at")
                    elif field_key in {"owner", "status"}:
                        value = format_owner(value) if field_key == "owner" else format_status(value)
                    elif field_key in {"duration_seconds", "total_meeting_duration_seconds"}:
                        value = format_duration(value)
                    detail_parts.append(f"<b>{esc(field)}:</b> {esc(value)}")
                detail = "<br>".join(detail_parts)
                rows.append(f"<tr><td>{detail}</td></tr>")
            if not rows:
                return ""
            return f"<h2>{esc(title)}</h2><table>{''.join(rows)}</table>"

        meetings = items_table("Toplantılar", "meetings", (("Toplantı", "title"), ("Tarih", "date"), ("Süre", "duration_seconds"), ("Özet", "executive_summary")))
        actions = "" if report.get("report_type") in {"daily", "weekly", "custom"} else items_table("Aksiyonlar", "actions", (("Aksiyon", "action_title"), ("Açıklama", "description"), ("Sorumlu", "owner"), ("Termin", "due_date"), ("Durum", "status"), ("Kaynak toplantı", "meeting_title")))
        sections = "".join((
            items_table("Dönemde oluşturulan aksiyonlar", "new_actions", (("Aksiyon", "action_title"), ("Sorumlu", "owner"), ("Termin", "due_date"), ("Durum", "status"), ("Kaynak toplantı", "meeting_title"))),
            items_table("Önceki dönemden devreden açık aksiyonlar", "carryover_open_actions", (("Aksiyon", "action_title"), ("Sorumlu", "owner"), ("Termin", "due_date"), ("Durum", "status"), ("Kaynak toplantı", "meeting_title"))),
            items_table(
                "Onay bekleyen taslaklar", "pending_drafts",
                (("Aksiyon", "action_title"), ("Sorumlu", "owner"), ("Termin", "due_date"), ("Durum", "status")),
                items=[item for item in report.get("pending_drafts", []) if item not in report.get("overdue_pending_drafts", [])],
            ),
            items_table("Termin geçmiş, onay bekleyen taslaklar", "overdue_pending_drafts", (("Aksiyon", "action_title"), ("Sorumlu", "owner"), ("Termin", "due_date"), ("Durum", "status"))),
            items_table("Kararlar", "decisions", (("Karar", "title"), ("Açıklama", "description"), ("Toplantı", "meeting_title"))),
            items_table("Tamamlanan çalışmalar", "completed_work", (("Çalışma", "title"), ("Açıklama", "description"), ("Toplantı", "meeting_title"))),
            items_table("Riskler", "risks", (("Risk", "title"), ("Açıklama", "description"), ("Toplantı", "meeting_title"))),
            items_table("Engeller", "blockers", (("Engel", "title"), ("Açıklama", "description"), ("Toplantı", "meeting_title"))),
            items_table("Devam eden işler", "ongoing_work", (("Aksiyon", "action_title"), ("Sorumlu", "owner"), ("Termin", "due_date"), ("Durum", "status"), ("Kaynak toplantı", "meeting_title"))),
            items_table("Onaylı geciken aksiyonlar", "overdue_actions", (("Aksiyon", "action_title"), ("Sorumlu", "owner"), ("Termin", "due_date"), ("Kaynak toplantı", "meeting_title"))),
            items_table("Dönemde tamamlanan aksiyonlar", "period_completed_actions", (("Aksiyon", "action_title"), ("Tarih", "changed_at"), ("Toplantı", "meeting_title"))),
        ))
        ai_section = ""
        evaluation = report.get("ai_evaluation")
        if isinstance(evaluation, dict):
            summary = str(evaluation.get("executive_summary") or "").strip()
            if summary:
                ai_section = f"<h2>AI değerlendirmesi</h2><p>{esc(summary)}</p>"
            for title, key in (("Önerilen öncelikler", "recommended_priorities"), ("Riskler ve engeller", "risks_and_blockers")):
                entries = evaluation.get(key, [])
                rows = []
                for item in entries if isinstance(entries, list) else []:
                    if not isinstance(item, dict):
                        continue
                    rows.append(f"<tr><td>{esc(item.get('text'))}</td></tr>")
                if rows:
                    ai_section += f"<h2>{esc(title)}</h2><table>{''.join(rows)}</table>"
        date_range = report.get("date_range") or {}
        history = report.get("historical_status") or {}
        return (
            "<!doctype html><html lang='tr'><head><meta charset='utf-8'>"
            "<meta name='viewport' content='width=device-width,initial-scale=1'>"
            f"<title>{esc(report.get('title'))}</title>"
            "<style>body{font:15px 'Segoe UI',Arial,sans-serif;color:#202638;max-width:900px;margin:36px auto;padding:0 20px}"
            "h1{color:#342d68}h2{margin-top:28px;border-bottom:1px solid #ddd;padding-bottom:6px}"
            "table{width:100%;border-collapse:collapse;margin:8px 0 18px}th,td{padding:8px;border:1px solid #e1e4ea;text-align:left;vertical-align:top}"
            "tr,li{break-inside:avoid;page-break-inside:avoid}h2{break-after:avoid-page;page-break-after:avoid}"
            "th{background:#f4f3fa}p.meta{color:#667085;font-size:13px}</style></head><body>"
            f"<h1>{esc(report.get('title'))}</h1>"
            f"<p class='meta'>Dönem: {esc(format_date(date_range.get('start')))} – {esc(format_date(date_range.get('end')))} · "
            f"Saat dilimi: {esc(report.get('timezone'))} · Oluşturulma: {esc(format_date(report.get('generated_at'), include_time=True))}</p>"
            f"<h2>Metrikler</h2><table>{metrics}</table>"
            f"<h2>Rapor kapsamındaki aksiyonların güncel durum dağılımı</h2><ul>{status_distribution}</ul>"
            f"<p>{esc(history.get('message', ''))}</p>{meetings}{sections}{actions}{ai_section}"
            "<p class='meta'>Bu rapor ham transkript içermiyor. İçerik yine de hassas toplantı bilgileri içerebilir.</p>"
            "</body></html>"
        )

    @classmethod
    def _export_pdf(cls, report: dict[str, Any], path: Path) -> None:
        try:
            from PySide6.QtCore import QSizeF
            from PySide6.QtGui import QPageLayout, QPageSize, QPdfWriter, QTextDocument
        except ImportError:
            raise ReportingError("PDF dışa aktarma için Qt PDF bileşenleri kullanılamıyor.") from None
        writer = QPdfWriter(str(path))
        writer.setPageSize(QPageSize(QPageSize.PageSizeId.A4))
        writer.setResolution(96)
        document = QTextDocument()
        document.setHtml(cls.to_html(report))
        page_layout = writer.pageLayout()
        page_rect = page_layout.paintRect(QPageLayout.Unit.Point)
        document.setPageSize(QSizeF(page_rect.width(), page_rect.height()))
        document.print_(writer)


__all__ = ["ReportingError", "ReportingService"]
