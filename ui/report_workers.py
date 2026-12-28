"""Rapor üretimi, AI değerlendirmesi ve dışa aktarma için Qt worker'ları."""

from __future__ import annotations

import logging
import time
from typing import Any

from PySide6.QtCore import QObject, Signal, Slot

from data_access.meeting_repository import MeetingRepository
from services.meeting_agent import MeetingAgentError, MeetingAgentService
from services.reporting_service import ReportingService

_AI_REPORT_LOGGER = logging.getLogger("meetingmind.ai_report")


class ReportBuildWorker(QObject):
    completed = Signal(object)
    failed = Signal(str)
    finished = Signal()

    def __init__(self, repository: MeetingRepository, options: dict[str, Any]) -> None:
        super().__init__()
        self.repository, self.options = repository, options

    @Slot()
    def run(self) -> None:
        try:
            self.completed.emit(ReportingService(self.repository).build_report(**self.options))
        except Exception as exc:
            self.failed.emit(str(exc) if type(exc).__name__ in {"ReportingError", "MeetingDataError"} else f"Rapor oluşturulamadı ({type(exc).__name__}).")
        finally:
            self.finished.emit()


class ReportEvaluationWorker(QObject):
    completed = Signal(object)
    failed = Signal(str)
    finished = Signal()
    statusChanged = Signal(str)

    def __init__(self, repository: MeetingRepository, report: dict[str, Any]) -> None:
        super().__init__()
        self.repository, self.report = repository, report

    @Slot()
    def run(self) -> None:
        started = time.perf_counter()
        succeeded = False
        _AI_REPORT_LOGGER.info("Qt evaluation worker started.")
        try:
            service = MeetingAgentService(
                self.repository, progress_callback=self.statusChanged.emit
            )
            result = service.evaluate_report(self.report)
            succeeded = True
            _AI_REPORT_LOGGER.info(
                "Qt evaluation worker received result; elapsed_s=%.2f.",
                time.perf_counter() - started,
            )
            self.completed.emit(result)
        except MeetingAgentError as exc:
            _AI_REPORT_LOGGER.warning("Qt evaluation worker emitted failure; code=%s.", exc.error_code)
            self.failed.emit(str(exc))
        except Exception as exc:
            _AI_REPORT_LOGGER.error(
                "Qt evaluation worker unexpected error; exception_type=%s.", type(exc).__name__
            )
            self.failed.emit(f"AI değerlendirmesi başarısız oldu ({type(exc).__name__}); deterministik rapor korundu.")
        finally:
            _AI_REPORT_LOGGER.info(
                "Qt evaluation worker finished signal; result=%s elapsed_s=%.2f.",
                "success" if succeeded else "failure",
                time.perf_counter() - started,
            )
            self.finished.emit()


class ReportExportWorker(QObject):
    completed = Signal(str)
    failed = Signal(str)
    finished = Signal()

    def __init__(self, report: dict[str, Any], file_format: str, destination: str) -> None:
        super().__init__()
        self.report, self.file_format, self.destination = report, file_format, destination

    @Slot()
    def run(self) -> None:
        try:
            ReportingService.export_report(self.report, self.file_format, self.destination)
            self.completed.emit(self.destination)
        except Exception as exc:
            self.failed.emit(str(exc) if type(exc).__name__ == "ReportingError" else f"Dışa aktarma başarısız oldu ({type(exc).__name__}).")
        finally:
            self.finished.emit()


__all__ = ["ReportBuildWorker", "ReportEvaluationWorker", "ReportExportWorker"]
