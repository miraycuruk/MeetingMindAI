"""AI Agent çağrısı ve onaylanmış aksiyon güncellemeleri için Qt worker'ları."""

from __future__ import annotations

import threading
from PySide6.QtCore import QObject, Signal, Slot

from data_access.sqlite_meeting_repository import SQLiteMeetingRepository
from services.meeting_agent import MeetingAgentError, MeetingAgentService, PendingActionUpdate


class AgentQueryWorker(QObject):
    statusChanged = Signal(str)
    resultReady = Signal(object)
    failed = Signal(object)
    finished = Signal()

    def __init__(
        self,
        repository: SQLiteMeetingRepository,
        question: str,
        history: list[dict[str, str]],
        *,
        stop_event: threading.Event | None = None,
    ) -> None:
        super().__init__()
        self.repository = repository
        self.question = question
        self.history = history
        self.stop_event = stop_event or threading.Event()

    def request_stop(self) -> None:
        self.stop_event.set()

    @Slot()
    def run(self) -> None:
        try:
            service = MeetingAgentService(self.repository, stop_event=self.stop_event)
            result = service.answer(
                self.question,
                conversation_history=self.history,
                progress_callback=self.statusChanged.emit,
            )
            self.resultReady.emit(result)
        except MeetingAgentError as exc:
            self.failed.emit({"message": str(exc), "run_id": exc.run_id})
        except Exception as exc:
            self.failed.emit({
                "message": f"AI Asistan isteği tamamlanamadı ({type(exc).__name__}).",
                "run_id": None,
            })
        finally:
            self.finished.emit()


class ActionApprovalWorker(QObject):
    completed = Signal(str, bool, str)
    finished = Signal()

    def __init__(self, repository: SQLiteMeetingRepository, proposal: PendingActionUpdate) -> None:
        super().__init__()
        self.repository = repository
        self.proposal = proposal

    @Slot()
    def run(self) -> None:
        try:
            self.repository.record_action_status_change(
                self.proposal.action_id,
                self.proposal.proposed_status,
                user_confirmed=True,
                source="user",
                source_detail="AI Asistan önerisi kullanıcı tarafından UI'da onaylandı.",
                expected_status=self.proposal.current_status,
            )
            self.completed.emit(self.proposal.proposal_id, True, "Aksiyon durumu güncellendi.")
        except Exception as exc:
            message = str(exc) if hasattr(exc, "error_code") or type(exc).__name__ == "MeetingDataError" else "Aksiyon güncellenemedi; ayrıntılar gizlendi."
            self.completed.emit(self.proposal.proposal_id, False, message)
        finally:
            self.finished.emit()


class ActionProposalDecisionWorker(QObject):
    completed = Signal(str, bool, str)
    finished = Signal()

    def __init__(self, repository: SQLiteMeetingRepository, proposal_id: str, approved: bool) -> None:
        super().__init__()
        self.repository = repository
        self.proposal_id = proposal_id
        self.approved = approved

    @Slot()
    def run(self) -> None:
        try:
            if self.approved:
                result = self.repository.approve_action_update_proposal(self.proposal_id)
                if result == "invalidated":
                    self.completed.emit(self.proposal_id, False, "Öneri geçersiz: aksiyon öneri oluşturulduktan sonra değişmiş.")
                else:
                    self.completed.emit(self.proposal_id, True, "Öneri onaylandı; aksiyon ve toplantı bağlantısı kaydedildi.")
            else:
                changed = self.repository.reject_action_update_proposal(self.proposal_id)
                self.completed.emit(
                    self.proposal_id, changed,
                    "Öneri reddedildi; aksiyon değiştirilmedi." if changed else "Öneri artık beklemede değil.",
                )
        except Exception as exc:
            message = str(exc) if type(exc).__name__ == "MeetingDataError" else "Öneri işlenemedi; ayrıntılar gizlendi."
            self.completed.emit(self.proposal_id, False, message)
        finally:
            self.finished.emit()


class ActionDraftApprovalWorker(QObject):
    completed = Signal(str, bool, str)
    finished = Signal()

    def __init__(self, repository: SQLiteMeetingRepository, action_id: str) -> None:
        super().__init__()
        self.repository = repository
        self.action_id = action_id

    @Slot()
    def run(self) -> None:
        try:
            self.repository.record_action_status_change(
                self.action_id,
                "planlandı",
                user_confirmed=True,
                source="user",
                source_detail="Yeni aksiyon taslağı Aksiyon Merkezi'nde kullanıcı tarafından onaylandı.",
                expected_status="taslak",
            )
            self.completed.emit(self.action_id, True, "Aksiyon onaylandı ve Yapılacak durumuna alındı.")
        except Exception as exc:
            message = str(exc) if type(exc).__name__ == "MeetingDataError" else "Taslak onaylanamadı; ayrıntılar gizlendi."
            self.completed.emit(self.action_id, False, message)
        finally:
            self.finished.emit()


__all__ = [
    "ActionApprovalWorker", "ActionDraftApprovalWorker", "ActionProposalDecisionWorker", "AgentQueryWorker"
]
