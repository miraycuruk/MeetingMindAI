"""UI dışındaki cihaz keşfi, Live ses akışı ve analiz işleri."""

from __future__ import annotations

import threading
from datetime import datetime, timedelta, timezone
from typing import Any
from uuid import uuid4
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from PySide6.QtCore import QObject, Signal, Slot

from data_access.meeting_repository import MeetingDataError, MeetingRepository
from services.audio_capture import list_wasapi_devices
from services.live_meeting import LiveMeetingService
from services.meeting_analysis import (
    AI_ANALYSIS_LOGGER,
    MeetingAnalysisError,
    MeetingAnalysisService,
)
from services.meeting_agent import MeetingAgentError, MeetingAgentService


def _local_now() -> datetime:
    try:
        zone = ZoneInfo("Europe/Istanbul")
    except ZoneInfoNotFoundError:
        zone = timezone(timedelta(hours=3), name="Europe/Istanbul")
    return datetime.now(zone)


class DeviceDiscoveryWorker(QObject):
    devicesReady = Signal(object)
    failed = Signal(str)
    finished = Signal()

    @Slot()
    def run(self) -> None:
        try:
            self.devicesReady.emit(list_wasapi_devices())
        except Exception as exc:
            self.failed.emit(str(exc) if isinstance(exc, RuntimeError) else f"Aygıt listesi alınamadı ({type(exc).__name__}).")
        finally:
            self.finished.emit()


class LiveMeetingWorker(QObject):
    statusChanged = Signal(str)
    meetingStarted = Signal(object)
    captureStopped = Signal(float)
    interimReceived = Signal(str, float, str)
    finalReceived = Signal(object)
    finished = Signal(object)

    def __init__(
        self,
        *,
        title: str,
        meeting_type: str,
        consent_confirmed: bool,
        microphone_index: int,
        output_index: int,
        microphone_name: str,
        output_name: str,
        repository: MeetingRepository,
        is_synthetic: bool = False,
        vocabulary_enabled: bool = False,
        vocabulary_terms: list[str] | None = None,
        stop_event: threading.Event | None = None,
    ) -> None:
        super().__init__()
        self.meeting_id = uuid4().hex
        self.title = title
        self.meeting_type = meeting_type
        self.consent_confirmed = bool(consent_confirmed)
        self.microphone_index = microphone_index
        self.output_index = output_index
        self.microphone_name = microphone_name
        self.output_name = output_name
        self.repository = repository
        self.is_synthetic = bool(is_synthetic)
        self.vocabulary_enabled = bool(vocabulary_enabled)
        self.vocabulary_terms = list(vocabulary_terms or [])
        self.stop_event = stop_event or threading.Event()
        self._storage_error: str | None = None
        self._record: dict[str, Any] = {
            "meeting_id": self.meeting_id,
            "meeting_title": title,
            "meeting_type": meeting_type,
            "is_synthetic": self.is_synthetic,
            "consent_confirmed": self.consent_confirmed,
            "timezone": "Europe/Istanbul",
            "created_at": _local_now().isoformat(),
            "meeting_datetime": None,
            "started_at": None,
            "ended_at": None,
            "duration_seconds": None,
            "devices": {
                "MIC": {"name": microphone_name, "index": microphone_index},
                "SYSTEM": {"name": output_name, "index": output_index},
            },
            "audio_formats": {},
            "transcription_format": None,
            "timestamp_semantics": "timestamp_seconds API yanıt zamanıdır; konuşma başlangıcı değildir.",
            "transcript_segments": [],
            "interim_transcripts": {},
            "analysis": {},
            "analysis_status": "not_started",
            "analysis_error": None,
            "session_status": "connecting",
            "metrics": {},
            "storage_error": None,
        }

    def request_stop(self) -> None:
        self.stop_event.set()

    @Slot()
    def run(self) -> None:
        self._save_record()
        service = LiveMeetingService(
            microphone_index=self.microphone_index,
            output_index=self.output_index,
            consent_confirmed=self.consent_confirmed,
            vocabulary_enabled=self.vocabulary_enabled,
            vocabulary_terms=self.vocabulary_terms,
            stop_event=self.stop_event,
            event_callback=self._handle_service_event,
        )
        self.statusChanged.emit("Gemini Live bağlantıları hazırlanıyor…")
        result = service.run()

        self._record["started_at"] = result.started_at
        self._record["meeting_datetime"] = result.started_at
        self._record["ended_at"] = result.ended_at
        self._record["duration_seconds"] = result.duration_seconds
        self._record["session_status"] = result.status
        self._record["metrics"] = result.metrics
        if result.error:
            self._record["session_error"] = result.error

        self.statusChanged.emit("Toplantı kaydediliyor…")
        self._save_record()
        analysis_status = "not_run"
        analysis_error: str | None = None
        segments = list(self._record["transcript_segments"])
        if segments and result.started_at:
            self._record["analysis_status"] = "running"
            self._save_record()
            self.statusChanged.emit("Toplantı analizi hazırlanıyor…")
            AI_ANALYSIS_LOGGER.info(
                "Live meeting analysis dispatched; final_segments=%d.",
                sum(bool(item.get("is_final")) for item in segments),
            )
            try:
                # Senkron servis bu QThread üzerinde çalışır; ana UI thread'i serbest kalır.
                analysis_result = MeetingAnalysisService().analyze_meeting(
                    meeting_id=self.meeting_id,
                    meeting_title=self.title,
                    meeting_datetime=result.started_at,
                    timezone="Europe/Istanbul",
                    transcript_segments=segments,
                )
                self._record["analysis"] = analysis_result.analysis
                analysis_status = (
                    "completed"
                    if result.status == "completed"
                    else "completed_partial"
                )
                self._record["analysis_status"] = analysis_status
                self._record["analysis_model"] = analysis_result.model_name
                self._record["analysis_created_at"] = _local_now().isoformat()
                self._record["analysis_request_seconds"] = analysis_result.request_seconds
                self._record["analysis_token_usage"] = analysis_result.token_usage
                AI_ANALYSIS_LOGGER.info(
                    "Live meeting analysis result ready; status=%s request_seconds=%.2f.",
                    analysis_status, analysis_result.request_seconds,
                )
            except Exception as exc:
                analysis_status = "failed"
                analysis_error = (
                    str(exc)
                    if isinstance(exc, MeetingAnalysisError)
                    else f"Toplantı analizi başarısız oldu ({type(exc).__name__}); ayrıntılar gizlendi."
                )
                self._record["analysis_status"] = "failed"
                self._record["analysis_error"] = analysis_error
                AI_ANALYSIS_LOGGER.error(
                    "Live meeting analysis failed in worker; error_type=%s.", type(exc).__name__
                )
            self._save_record()
        elif segments:
            analysis_status = "failed"
            analysis_error = "Gerçek toplantı başlangıç zamanı yok; analiz çalıştırılmadı."
            self._record["analysis_status"] = analysis_status
            self._record["analysis_error"] = analysis_error
            self._save_record()
        else:
            analysis_error = "Nihai transkript alınmadığı için analiz çalıştırılmadı."
            self._record["analysis_status"] = "not_run"
            self._record["analysis_error"] = analysis_error
            self._save_record()

        if self._storage_error:
            self._record["storage_error"] = self._storage_error
        self.statusChanged.emit("Toplantı kaydediliyor…")
        self._save_record()
        self.finished.emit(
            {
                "meeting_id": self.meeting_id,
                "meeting_title": self.title,
                "session_status": self._record["session_status"],
                "analysis_status": analysis_status,
                "analysis_error": analysis_error,
                "session_error": self._record.get("session_error"),
                "storage_error": self._storage_error,
                "analysis": self._record.get("analysis", {}),
                "transcript_segments": list(self._record["transcript_segments"]),
                "started_at": result.started_at,
                "ended_at": result.ended_at,
                "duration_seconds": result.duration_seconds,
                "metrics": result.metrics,
            }
        )

    def _handle_service_event(self, event: dict[str, Any]) -> None:
        kind = event.get("kind")
        if kind == "status":
            self.statusChanged.emit(str(event.get("text", "")))
        elif kind == "meeting_started":
            started_at = event.get("started_at")
            self._record["started_at"] = started_at
            self._record["meeting_datetime"] = started_at
            self._record["devices"] = {
                "MIC": {"name": event.get("devices", {}).get("MIC"), "index": self.microphone_index},
                "SYSTEM": {
                    "name": event.get("output_name", self.output_name),
                    "index": event.get("output_index", self.output_index),
                    "loopback_name": event.get("devices", {}).get("SYSTEM"),
                    "loopback_index": event.get("loopback_index"),
                },
            }
            self._record["audio_formats"] = event.get("formats", {})
            self._record["transcription_format"] = event.get("target_format")
            self._record["session_status"] = "recording"
            self._save_record()
            self.meetingStarted.emit(event)
        elif kind == "interim":
            source = str(event.get("source", ""))
            self._record["interim_transcripts"][source] = {
                "timestamp_seconds": float(event.get("timestamp_seconds", 0.0)),
                "text": str(event.get("text", "")),
                "is_final": False,
            }
            self._save_record()
            self.interimReceived.emit(
                source,
                float(event.get("timestamp_seconds", 0.0)),
                str(event.get("text", "")),
            )
        elif kind == "final":
            segment = {key: value for key, value in event.items() if key != "kind"}
            self._record["transcript_segments"].append(segment)
            self._record["interim_transcripts"].pop(str(segment.get("source", "")), None)
            self._save_record()
            self.finalReceived.emit(segment)
        elif kind == "audio_end_sent":
            self.statusChanged.emit(f"{event.get('source', '')} ses akışı tamamlandı; final metin bekleniyor…")
        elif kind == "capture_stopped":
            self.captureStopped.emit(float(event.get("duration_seconds", 0.0)))

    def _save_record(self) -> None:
        try:
            self.repository.save_meeting(self._record)
        except MeetingDataError as exc:
            self._storage_error = str(exc)
        except Exception as exc:
            self._storage_error = f"Toplantı kaydı yazılamadı ({type(exc).__name__})."


class MeetingAnalysisRetryWorker(QObject):
    """Kayıtlı final transkripti yeniden analiz eder; yeni toplantı veya ses kaydı üretmez."""

    statusChanged = Signal(str, str)
    completed = Signal(object)
    failed = Signal(object)
    finished = Signal()

    def __init__(
        self,
        meeting_id: str,
        repository: MeetingRepository,
        *,
        service_factory: Any = MeetingAnalysisService,
    ) -> None:
        super().__init__()
        self.meeting_id = meeting_id
        self.repository = repository
        self.service_factory = service_factory

    @Slot()
    def run(self) -> None:
        meeting = None
        analysis_started = False
        try:
            AI_ANALYSIS_LOGGER.info("Retry worker started; saved transcript will be reused.")
            meeting = self.repository.get_meeting(self.meeting_id)
            if meeting is None:
                raise MeetingAnalysisError("Yeniden analiz edilecek toplantı bulunamadı.")
            if meeting.analysis_status not in {"failed", "not_run", "not_started"}:
                raise MeetingAnalysisError("Yalnızca analiz edilmemiş veya başarısız toplantılar yeniden analiz edilebilir.")
            meeting_datetime = meeting.started_at or meeting.meeting_datetime
            if not meeting_datetime:
                raise MeetingAnalysisError("Toplantı başlangıç zamanı bulunmadığı için analiz çalıştırılamadı.")
            segments = self.repository.get_transcript(self.meeting_id, final_only=True)
            if not segments:
                raise MeetingAnalysisError("Yeniden analiz için kayıtlı nihai transkript bulunamadı.")

            self.repository.update_analysis_status(self.meeting_id, "running")
            analysis_started = True
            self.statusChanged.emit(self.meeting_id, "Kayıtlı nihai transkript analiz ediliyor…")
            AI_ANALYSIS_LOGGER.info("Retry worker loaded final_segments=%d.", len(segments))
            result = self.service_factory().analyze_meeting(
                meeting_id=self.meeting_id,
                meeting_title=meeting.title,
                meeting_datetime=meeting_datetime,
                timezone="Europe/Istanbul",
                transcript_segments=segments,
            )
            analysis_status = "completed" if meeting.session_status == "completed" else "completed_partial"
            self.repository.save_analysis(
                self.meeting_id,
                result.analysis,
                model_name=result.model_name,
                created_at=_local_now().isoformat(),
                request_seconds=result.request_seconds,
                token_usage=result.token_usage,
                analysis_status=analysis_status,
            )
            AI_ANALYSIS_LOGGER.info("Retry analysis result persisted; analysis_status=%s.", analysis_status)
            self.completed.emit({
                "meeting_id": self.meeting_id,
                "analysis_status": analysis_status,
                "analysis": result.analysis,
            })
        except Exception as exc:
            message = (
                str(exc)
                if isinstance(exc, MeetingAnalysisError)
                else f"Toplantı analizi başarısız oldu ({type(exc).__name__}); hassas ayrıntılar gizlendi."
            )
            if meeting is not None and analysis_started:
                try:
                    self.repository.update_analysis_status(self.meeting_id, "failed", message[:1200])
                except Exception as save_exc:
                    message += f" Analiz hata durumu kaydedilemedi ({type(save_exc).__name__})."
            AI_ANALYSIS_LOGGER.error(
                "Retry analysis failed; error_type=%s.", type(exc).__name__
            )
            self.failed.emit({"meeting_id": self.meeting_id, "message": message})
        finally:
            self.finished.emit()


class ActionReconciliationWorker(QObject):
    statusChanged = Signal(str)
    completed = Signal(object)
    failed = Signal(object)
    finished = Signal()

    def __init__(
        self, meeting_id: str, repository: MeetingRepository, *, force: bool = False,
        include_synthetic: bool = False,
    ) -> None:
        super().__init__()
        self.meeting_id = meeting_id
        self.repository = repository
        self.force = force
        self.include_synthetic = include_synthetic

    @Slot()
    def run(self) -> None:
        try:
            result = MeetingAgentService(self.repository).reconcile_meeting_actions(
                self.meeting_id,
                progress_callback=self.statusChanged.emit,
                force=self.force,
                include_synthetic=self.include_synthetic,
            )
            self.completed.emit(result)
        except MeetingAgentError as exc:
            diagnostic = getattr(exc, "diagnostic_detail", None)
            message = str(exc)
            if diagnostic:
                message = f"{message} · Tanı: {diagnostic}"
            self.failed.emit({"meeting_id": self.meeting_id, "message": message, "error_code": exc.error_code})
        except Exception as exc:
            self.failed.emit({
                "meeting_id": self.meeting_id,
                "message": f"Aksiyon eşleştirmesi başarısız oldu ({type(exc).__name__}).",
                "error_code": "unexpected",
            })
        finally:
            self.finished.emit()

