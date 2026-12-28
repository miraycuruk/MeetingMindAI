"""Ana pencere, toplantı başlatma ve Qt worker yaşam döngüsü."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

from app_config import get_app_paths
from PySide6.QtCore import QThread
from PySide6.QtGui import QCloseEvent
from PySide6.QtWidgets import (
    QFrame,
    QFileDialog,
    QHBoxLayout,
    QMainWindow,
    QMessageBox,
    QPushButton,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from data_access.meeting_repository import MeetingDataError, MeetingRecord, MeetingRepository
from security.gemini_credentials import GeminiCredentialError, api_key_is_configured
from ui.action_center_page import ActionCenterPage
from ui.agent_workers import (
    ActionApprovalWorker,
    ActionDraftApprovalWorker,
    ActionProposalDecisionWorker,
    AgentQueryWorker,
)
from ui.common import label
from ui.future_pages import AssistantPage, ReportsPage, SettingsPage
from ui.live_meeting_page import LiveMeetingPage
from ui.meeting_workers import (
    ActionReconciliationWorker,
    DeviceDiscoveryWorker,
    LiveMeetingWorker,
    MeetingAnalysisRetryWorker,
)
from ui.report_workers import ReportBuildWorker, ReportEvaluationWorker, ReportExportWorker
from ui.meetings_page import MeetingsPage
from ui.new_meeting_dialog import NewMeetingDialog
from services.meeting_agent import PendingActionUpdate
from services.technical_vocabulary import TechnicalVocabularyStore, VocabularyError


_ACTION_RECONCILIATION_LOGGER = logging.getLogger("meetingmind.ai_reconciliation")


class MainWindow(QMainWindow):
    def __init__(
        self,
        meetings: list[MeetingRecord],
        actions: list[dict[str, Any]],
        repository: MeetingRepository,
    ) -> None:
        super().__init__()
        self.setWindowTitle("MeetingMind AI")
        self.resize(1280, 820)
        self.setMinimumSize(960, 640)
        self.repository = repository
        self._nav_buttons: dict[str, QPushButton] = {}
        self.live_nav_button = QPushButton("● Canlı toplantı")
        self.live_nav_button.setObjectName("primaryButton")
        self.live_nav_button.hide()
        self.live_nav_button.clicked.connect(lambda: self._set_page(5))
        self._active_thread: QThread | None = None
        self._active_worker: LiveMeetingWorker | None = None
        self._discovery_threads: set[QThread] = set()
        self._agent_threads: set[QThread] = set()
        self._agent_workers: dict[QThread, Any] = {}
        self._agent_query_thread: QThread | None = None
        self._reconciliation_threads: dict[str, QThread] = {}
        self._analysis_retry_threads: dict[str, QThread] = {}
        self._pending_proposal_decisions: set[str] = set()
        self._pending_draft_approvals: set[str] = set()
        self._pending_close = False

        self.meetings_page = MeetingsPage(meetings)
        try:
            proposals = self.repository.list_action_update_proposals(status="pending", limit=50)
            reconciliation_runs = self.repository.list_action_reconciliation_runs(limit=50)
        except MeetingDataError:
            proposals, reconciliation_runs = [], []
        visible_action_meetings = [meeting for meeting in meetings if not meeting.is_synthetic]
        self.action_page = ActionCenterPage(
            visible_action_meetings, actions, proposals, reconciliation_runs
        )
        self.assistant_page = AssistantPage()
        self.reports_page = ReportsPage()
        self.reports_page.set_meetings(meetings)
        self.settings_page = SettingsPage()
        self.live_page = LiveMeetingPage()

        root = QWidget()
        layout = QVBoxLayout(root)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        layout.addWidget(self._top_bar())

        self.pages = QStackedWidget()
        for page in (
            self.meetings_page,
            self.action_page,
            self.assistant_page,
            self.reports_page,
            self.settings_page,
            self.live_page,
        ):
            self.pages.addWidget(page)
        layout.addWidget(self.pages, 1)
        self.setCentralWidget(root)

        self.meetings_page.newMeetingRequested.connect(self._open_new_meeting)
        self.meetings_page.reanalyzeMeetingRequested.connect(self._reanalyze_meeting)
        self.action_page.openMeetingRequested.connect(self._open_meeting)
        self.action_page.proposalDecisionRequested.connect(self._decide_action_proposal)
        self.action_page.retryReconciliationRequested.connect(self._start_action_reconciliation)
        self.action_page.syntheticVisibilityChanged.connect(self._synthetic_visibility_changed)
        self.action_page.newActionApprovalRequested.connect(self._approve_new_action_draft)
        self.live_page.stopRequested.connect(self._request_stop)
        self.live_page.openMeetingRequested.connect(self._open_meeting)
        self.assistant_page.querySubmitted.connect(self._ask_agent)
        self.assistant_page.openMeetingRequested.connect(self._open_meeting)
        self.assistant_page.actionApprovalRequested.connect(self._approve_action_update)
        self.reports_page.reportRequested.connect(self._build_report)
        self.reports_page.evaluationRequested.connect(self._evaluate_report)
        self.reports_page.exportRequested.connect(self._export_report)
        self.reports_page.openMeetingRequested.connect(self._open_meeting)
        self._set_page(0)

    def _top_bar(self) -> QFrame:
        bar = QFrame()
        bar.setObjectName("topBar")
        layout = QHBoxLayout(bar)
        layout.setContentsMargins(22, 10, 18, 10)
        layout.setSpacing(8)
        layout.addWidget(label("◈  MeetingMind AI", "brand"))
        layout.addSpacing(24)
        for title, index in (
            ("Toplantılar", 0),
            ("Aksiyon Merkezi", 1),
            ("AI Asistan", 2),
            ("Raporlar", 3),
        ):
            button = QPushButton(title)
            button.setCheckable(True)
            button.clicked.connect(lambda _checked=False, page=index: self._set_page(page))
            self._nav_buttons[title] = button
            layout.addWidget(button)
        layout.addWidget(self.live_nav_button)
        layout.addStretch(1)
        settings = QPushButton("⚙  Ayarlar")
        settings.clicked.connect(lambda: self._set_page(4))
        layout.addWidget(settings)
        return bar

    def _set_page(self, index: int) -> None:
        self.pages.setCurrentIndex(index)
        for button in self._nav_buttons.values():
            button.setChecked(False)
        if index < 4:
            title = ("Toplantılar", "Aksiyon Merkezi", "AI Asistan", "Raporlar")[index]
            self._nav_buttons[title].setChecked(True)

    def _open_new_meeting(self) -> None:
        if not self._require_api_key("canlı toplantı başlatmak"):
            return
        if self._active_thread is not None and self._active_thread.isRunning():
            QMessageBox.information(self, "Toplantı sürüyor", "Önce açık toplantıyı durdurup tamamlayın.")
            self._set_page(5)
            return

        dialog = NewMeetingDialog(self)
        discovery_thread = QThread(self)
        discovery_worker = DeviceDiscoveryWorker()
        discovery_worker.moveToThread(discovery_thread)
        discovery_thread.started.connect(discovery_worker.run)
        discovery_worker.devicesReady.connect(dialog.populate_devices)
        discovery_worker.failed.connect(dialog.show_device_error)
        discovery_worker.finished.connect(discovery_thread.quit)
        discovery_worker.finished.connect(discovery_worker.deleteLater)
        self._discovery_threads.add(discovery_thread)
        discovery_thread.finished.connect(
            lambda current=discovery_thread: self._device_thread_finished(current)
        )
        discovery_thread.finished.connect(discovery_thread.deleteLater)
        discovery_thread.start()

        if dialog.exec() != NewMeetingDialog.DialogCode.Accepted:
            return
        try:
            configuration = dialog.meeting_configuration()
        except (ValueError, TypeError) as exc:
            QMessageBox.warning(self, "Toplantı başlatılamadı", str(exc))
            return
        self._start_meeting(configuration)

    def _start_meeting(self, configuration: dict[str, Any]) -> None:
        if not self._require_api_key("canlı toplantı başlatmak"):
            return
        try:
            vocabulary = TechnicalVocabularyStore().load()
        except VocabularyError as exc:
            QMessageBox.warning(self, "Sözlük okunamadı", str(exc))
            return
        thread = QThread(self)
        worker = LiveMeetingWorker(
            title=configuration["title"],
            meeting_type=configuration["meeting_type"],
            consent_confirmed=configuration["consent_confirmed"],
            microphone_index=configuration["microphone_index"],
            output_index=configuration["output_index"],
            microphone_name=configuration["microphone_name"],
            output_name=configuration["output_name"],
            is_synthetic=configuration.get("is_synthetic", False),
            repository=self.repository,
            vocabulary_enabled=vocabulary["enabled"],
            vocabulary_terms=vocabulary["terms"] if vocabulary["enabled"] else [],
        )
        worker.moveToThread(thread)
        thread.started.connect(worker.run)
        worker.statusChanged.connect(self.live_page.set_status)
        worker.meetingStarted.connect(self.live_page.meeting_started)
        worker.captureStopped.connect(self.live_page.capture_stopped)
        worker.interimReceived.connect(self.live_page.update_interim)
        worker.finalReceived.connect(self.live_page.add_final)
        worker.finished.connect(self._meeting_finished)
        worker.finished.connect(thread.quit)
        worker.finished.connect(worker.deleteLater)
        thread.finished.connect(lambda: self._meeting_thread_finished(thread))
        thread.finished.connect(thread.deleteLater)

        self._active_thread = thread
        self._active_worker = worker
        self.live_page.begin(
            worker.meeting_id,
            configuration["title"],
            configuration["microphone_name"],
            configuration["output_name"],
        )
        self.live_nav_button.show()
        self._set_page(5)
        thread.start()

    def _request_stop(self) -> None:
        if self._active_worker is not None:
            self._active_worker.request_stop()

    def _ask_agent(self, question: str) -> None:
        if not self._require_api_key("AI Asistanı kullanmak"):
            return
        if self._agent_query_thread is not None and self._agent_query_thread.isRunning():
            return
        self.assistant_page.add_user_message(question)
        self.assistant_page.set_busy(True, "Agent başlatılıyor…")
        thread = QThread(self)
        worker = AgentQueryWorker(
            self.repository, question, list(self.assistant_page.conversation_history[:-1])
        )
        worker.moveToThread(thread)
        thread.started.connect(worker.run)
        worker.statusChanged.connect(self._agent_status_changed)
        worker.resultReady.connect(self.assistant_page.show_result)
        worker.failed.connect(self.assistant_page.show_error)
        worker.finished.connect(thread.quit)
        worker.finished.connect(worker.deleteLater)
        thread.finished.connect(self._agent_thread_finished_from_sender)
        thread.finished.connect(thread.deleteLater)
        self._agent_threads.add(thread)
        self._agent_workers[thread] = worker
        self._agent_query_thread = thread
        thread.start()

    def _approve_action_update(self, proposal: PendingActionUpdate) -> None:
        if not isinstance(proposal, PendingActionUpdate):
            return
        self.assistant_page.set_proposal_busy(proposal.proposal_id, True)
        thread = QThread(self)
        worker = ActionApprovalWorker(self.repository, proposal)
        worker.moveToThread(thread)
        thread.started.connect(worker.run)
        worker.completed.connect(self.assistant_page.finish_proposal)
        worker.completed.connect(self._action_approval_completed)
        worker.finished.connect(thread.quit)
        worker.finished.connect(worker.deleteLater)
        thread.finished.connect(self._agent_thread_finished_from_sender)
        thread.finished.connect(thread.deleteLater)
        self._agent_threads.add(thread)
        self._agent_workers[thread] = worker
        thread.start()

    def _refresh_action_data(self) -> None:
        try:
            include_synthetic = self.action_page.include_synthetic
            meetings = self.repository.load_meetings()
            actions = self.repository.list_actions(include_synthetic=include_synthetic)
            proposals = self.repository.list_action_update_proposals(
                status="pending", include_synthetic=include_synthetic, limit=50
            )
            reconciliation_runs = self.repository.list_action_reconciliation_runs(
                include_synthetic=include_synthetic, limit=50
            )
            meetings = [meeting for meeting in meetings if include_synthetic or not meeting.is_synthetic]
            self.action_page.update_meetings(meetings, actions, proposals, reconciliation_runs)
        except MeetingDataError as exc:
            self.action_page.set_matching_message(f"Aksiyon merkezi yenilenemedi: {exc}")

    def _synthetic_visibility_changed(self, _enabled: bool) -> None:
        self._refresh_action_data()

    def _agent_status_changed(self, text: str) -> None:
        self.assistant_page.set_busy(True, text)

    def _action_approval_completed(self, _proposal_id: str, success: bool, _message: str) -> None:
        if success:
            self._refresh_action_data()

    def _agent_thread_finished_from_sender(self) -> None:
        thread = self.sender()
        if isinstance(thread, QThread):
            self._agent_thread_finished(thread)

    def _agent_thread_finished(self, thread: QThread) -> None:
        self._agent_threads.discard(thread)
        self._agent_workers.pop(thread, None)
        if self._agent_query_thread is thread:
            self._agent_query_thread = None
        for meeting_id, active in list(self._reconciliation_threads.items()):
            if active is thread:
                self._reconciliation_threads.pop(meeting_id, None)
        for meeting_id, active in list(self._analysis_retry_threads.items()):
            if active is thread:
                self._analysis_retry_threads.pop(meeting_id, None)
        self._finish_pending_close_if_ready()

    def _meeting_finished(self, result: dict[str, Any]) -> None:
        meeting_id = str(result.get("meeting_id", ""))
        if result.get("storage_error"):
            self.live_page.show_result(result)
            return
        if not self._refresh_history(meeting_id):
            self.live_page.show_result(result)
            return
        self.live_page.stop_button.hide()
        self.live_nav_button.hide()
        self._set_page(0)
        if result.get("analysis_status") in {"completed", "completed_partial"}:
            self._start_action_reconciliation(meeting_id)

    def _reanalyze_meeting(self, meeting_id: str) -> None:
        if not self._require_api_key("toplantıyı yeniden analiz etmek"):
            return
        active = self._analysis_retry_threads.get(meeting_id)
        if active is not None and active.isRunning():
            self.meetings_page.set_analysis_retry_busy(meeting_id, True)
            return
        self.meetings_page.set_analysis_retry_busy(meeting_id, True)
        thread = QThread(self)
        worker = MeetingAnalysisRetryWorker(meeting_id, self.repository)
        worker.moveToThread(thread)
        thread.started.connect(worker.run)
        worker.statusChanged.connect(self.meetings_page.set_analysis_retry_status)
        worker.completed.connect(self._meeting_analysis_retry_completed)
        worker.failed.connect(self._meeting_analysis_retry_failed)
        worker.finished.connect(thread.quit)
        worker.finished.connect(worker.deleteLater)
        thread.finished.connect(self._agent_thread_finished_from_sender)
        thread.finished.connect(thread.deleteLater)
        self._analysis_retry_threads[meeting_id] = thread
        self._agent_threads.add(thread)
        self._agent_workers[thread] = worker
        thread.start()

    def _meeting_analysis_retry_completed(self, result: dict[str, Any]) -> None:
        meeting_id = str(result.get("meeting_id", ""))
        if not self._refresh_history(meeting_id):
            self.meetings_page.set_analysis_retry_status(meeting_id, "Analiz tamamlandı; toplantı geçmişi yenilenemedi.")

    def _meeting_analysis_retry_failed(self, result: dict[str, Any]) -> None:
        meeting_id = str(result.get("meeting_id", ""))
        if not self._refresh_history(meeting_id):
            self.meetings_page.set_analysis_retry_status(
                meeting_id, str(result.get("message") or "Analiz yeniden çalıştırılamadı.")
            )

    def _refresh_history(self, selected_id: str | None = None) -> bool:
        try:
            meetings = self.repository.load_meetings()
            include_synthetic = self.action_page.include_synthetic
            actions = self.repository.list_actions(include_synthetic=include_synthetic)
            proposals = self.repository.list_action_update_proposals(
                status="pending", include_synthetic=include_synthetic, limit=50
            )
            reconciliation_runs = self.repository.list_action_reconciliation_runs(
                include_synthetic=include_synthetic, limit=50
            )
        except MeetingDataError as exc:
            self.live_page.set_status(f"Toplantı geçmişi yenilenemedi: {exc}")
            return False
        self.meetings_page.update_meetings(meetings, selected_id or None)
        self.reports_page.set_meetings(meetings)
        action_meetings = [meeting for meeting in meetings if include_synthetic or not meeting.is_synthetic]
        self.action_page.update_meetings(
            action_meetings, actions, proposals, reconciliation_runs,
            select_meeting_id=selected_id,
        )
        return True

    def _build_report(self, options: dict[str, Any]) -> None:
        self.reports_page.set_busy(True, "Rapor SQLite verilerinden hazırlanıyor…")
        self._start_report_worker(ReportBuildWorker(self.repository, options),
                                  self.reports_page.show_report, self.reports_page.show_error)

    def _evaluate_report(self) -> None:
        if not self._require_api_key("AI rapor değerlendirmesi oluşturmak"):
            return
        report = self.reports_page.report()
        if not report:
            return
        self.reports_page.set_busy(True, "AI rapor değerlendirmesi hazırlanıyor…")
        self._start_report_worker(ReportEvaluationWorker(self.repository, report),
                                  self.reports_page.show_evaluation, self.reports_page.evaluation_failed)

    def _require_api_key(self, operation: str) -> bool:
        try:
            configured = api_key_is_configured()
        except GeminiCredentialError as exc:
            QMessageBox.warning(self, "Güvenli anahtar deposu kullanılamıyor", str(exc))
            self._set_page(4)
            return False
        if configured:
            return True
        QMessageBox.information(
            self,
            "Gemini API anahtarı gerekli",
            f"{operation.capitalize()} için Ayarlar bölümünden Gemini API anahtarı kaydedin. "
            "Yerel toplantı geçmişi ve deterministik raporlar kullanılabilir.",
        )
        self._set_page(4)
        return False

    def _export_report(self, file_format: str) -> None:
        report = self.reports_page.report()
        if not report:
            return
        filters = {
            "csv": ("CSV dosyası (*.csv)", ".csv"),
            "html": ("HTML dosyası (*.html)", ".html"),
            "pdf": ("PDF dosyası (*.pdf)", ".pdf"),
        }
        selected = filters.get(file_format)
        if not selected:
            return
        confirmation = QMessageBox.question(
            self,
            "Hassas toplantı bilgileri",
            "Dışa aktarılan rapor toplantı adları, özetler, kararlar ve aksiyonlar içerebilir. "
            "Ham transkript eklenmez. Dosyayı yerel olarak kaydetmek istiyor musunuz?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if confirmation != QMessageBox.StandardButton.Yes:
            return
        safe_title = str(report.get("title", "meeting-report"))
        for invalid_character in '<>:"/\\|?*':
            safe_title = safe_title.replace(invalid_character, "-")
        safe_title = safe_title.strip(" .") or "meeting-report"
        default_path = get_app_paths().reports_dir / f"{safe_title}{selected[1]}"
        path, _ = QFileDialog.getSaveFileName(
            self, "Raporu dışa aktar", str(default_path), selected[0]
        )
        if not path:
            return
        # Kaydet iletişim kutusuna uzantısız yol yazılmış olsa da seçilen biçim
        # ile dosya uzantısının eşleşmesini sağla.
        if not path.casefold().endswith(selected[1]):
            path = str(Path(path).with_suffix(selected[1]))
        self.reports_page.set_busy(True, f"{file_format.upper()} dosyası hazırlanıyor…")
        self._start_report_worker(ReportExportWorker(report, file_format, path),
                                  lambda value: self.reports_page.set_busy(False, f"Dışa aktarıldı: {value}"),
                                  self.reports_page.show_error)

    def _start_report_worker(self, worker: Any, on_completed: Any, on_failed: Any) -> None:
        thread = QThread(self)
        worker.moveToThread(thread)
        thread.started.connect(worker.run)
        if hasattr(worker, "statusChanged"):
            worker.statusChanged.connect(self.reports_page.set_progress_status)
        worker.completed.connect(on_completed)
        worker.failed.connect(on_failed)
        worker.finished.connect(thread.quit)
        worker.finished.connect(worker.deleteLater)
        thread.finished.connect(self._agent_thread_finished_from_sender)
        thread.finished.connect(thread.deleteLater)
        self._agent_threads.add(thread)
        self._agent_workers[thread] = worker
        thread.start()

    def _start_action_reconciliation(self, meeting_id: str, force: bool = False) -> None:
        if not self._require_api_key("aksiyon eşleştirmesi çalıştırmak"):
            self.action_page.set_matching_message("Gemini anahtarı olmadan aksiyon eşleştirmesi başlatılamaz.")
            self.action_page.set_matching_enabled(True)
            return
        active = self._reconciliation_threads.get(meeting_id)
        if active is not None and active.isRunning():
            self.action_page.set_matching_message("Bu toplantının aksiyon eşleştirmesi zaten çalışıyor.")
            return
        self.action_page.set_matching_message("Toplantılar arası aksiyonlar karşılaştırılıyor…")
        thread = QThread(self)
        worker = ActionReconciliationWorker(
            meeting_id, self.repository, force=force,
            include_synthetic=self.action_page.include_synthetic,
        )
        worker.moveToThread(thread)
        thread.started.connect(worker.run)
        worker.statusChanged.connect(self.action_page.set_matching_message)
        worker.completed.connect(self._action_reconciliation_completed)
        worker.failed.connect(self._action_reconciliation_failed)
        worker.finished.connect(thread.quit)
        worker.finished.connect(worker.deleteLater)
        thread.finished.connect(self._agent_thread_finished_from_sender)
        thread.finished.connect(thread.deleteLater)
        self._reconciliation_threads[meeting_id] = thread
        self._agent_threads.add(thread)
        self._agent_workers[thread] = worker
        thread.start()

    def _action_reconciliation_completed(self, result: Any) -> None:
        if getattr(result, "candidate_count", 0) == 0:
            message = "Eşleştirme tamamlandı; ilgili geçmiş aksiyon bulunmadı, Gemini çağrısı yapılmadı."
        elif (
            getattr(result, "model_proposal_count", None) is not None
            and getattr(result, "validated_proposal_count", None) is not None
        ):
            message = (
                f"Eşleştirme tamamlandı · {result.candidate_count} aday · "
                f"model {result.model_proposal_count} öneri · "
                f"{result.validated_proposal_count} doğrulandı · "
                f"{result.proposal_count} bekleyen öneri"
            )
        elif getattr(result, "proposal_count", 0):
            message = f"Eşleştirme tamamlandı; {result.proposal_count} öneri onay bekliyor."
        else:
            message = "Eşleştirme tamamlandı; doğrulanabilir güncelleme önerisi bulunmadı."
        self._refresh_action_data()
        result_meeting_id = getattr(result, "meeting_id", None)
        self.action_page.set_matching_message(message, str(result_meeting_id) if result_meeting_id else None)

    def _action_reconciliation_failed(self, value: dict[str, Any]) -> None:
        error_code = str(value.get("error_code") or "agent_error")
        meeting_id = str(value.get("meeting_id") or "")
        _ACTION_RECONCILIATION_LOGGER.warning(
            "Reconciliation failed; meeting_id=%s error_code=%s.", meeting_id, error_code
        )
        self._refresh_action_data()
        friendly = {
            "invalid_output": "Model yanıtı doğrulanamadı. Eşleştirmeyi yeniden deneyebilirsiniz.",
            "server_unavailable": "Gemini şu anda yanıt vermiyor. Biraz sonra yeniden deneyin.",
            "api_http_503": "Gemini geçici olarak yanıt vermedi. Biraz sonra yeniden deneyin.",
            "quota": "Gemini kullanım sınırına ulaşıldı.",
            "timeout": "Eşleştirme zaman aşımına uğradı. Yeniden deneyebilirsiniz.",
            "database": "Eşleştirme sonucu yerel kayda yazılamadı.",
            "meeting_not_found": "Toplantı bulunamadı veya mevcut seçim kapsamında değil.",
        }.get(error_code)
        if friendly is None and error_code.startswith("api_http_"):
            friendly = (
                "Gemini geçici olarak yanıt vermedi. Biraz sonra yeniden deneyin."
                if error_code.removeprefix("api_http_") in {"500", "502", "503", "504"}
                else "Gemini isteği reddedildi. API ayarlarını kontrol edin."
            )
        friendly = friendly or "Eşleştirme tamamlanamadı. Yeniden deneyebilirsiniz."
        self.action_page.set_matching_message(friendly, meeting_id or None)

    def _decide_action_proposal(self, proposal_id: str, approved: bool) -> None:
        if proposal_id in self._pending_proposal_decisions:
            return
        self._pending_proposal_decisions.add(proposal_id)
        self.action_page.set_proposal_busy(proposal_id, True)
        thread = QThread(self)
        worker = ActionProposalDecisionWorker(self.repository, proposal_id, approved)
        worker.moveToThread(thread)
        thread.started.connect(worker.run)
        worker.completed.connect(self._action_proposal_decision_completed)
        worker.finished.connect(thread.quit)
        worker.finished.connect(worker.deleteLater)
        thread.finished.connect(self._agent_thread_finished_from_sender)
        thread.finished.connect(thread.deleteLater)
        self._agent_threads.add(thread)
        self._agent_workers[thread] = worker
        thread.start()

    def _action_proposal_decision_completed(self, proposal_id: str, _success: bool, message: str) -> None:
        self._pending_proposal_decisions.discard(proposal_id)
        self._refresh_action_data()
        self.action_page.set_proposal_decision_result(proposal_id, message)

    def _approve_new_action_draft(self, action_id: str) -> None:
        if action_id in self._pending_draft_approvals:
            return
        self._pending_draft_approvals.add(action_id)
        thread = QThread(self)
        worker = ActionDraftApprovalWorker(self.repository, action_id)
        worker.moveToThread(thread)
        thread.started.connect(worker.run)
        worker.completed.connect(self._new_action_draft_approval_completed)
        worker.finished.connect(thread.quit)
        worker.finished.connect(worker.deleteLater)
        thread.finished.connect(self._agent_thread_finished_from_sender)
        thread.finished.connect(thread.deleteLater)
        self._agent_threads.add(thread)
        self._agent_workers[thread] = worker
        thread.start()

    def _new_action_draft_approval_completed(self, action_id: str, _success: bool, message: str) -> None:
        self._pending_draft_approvals.discard(action_id)
        self._refresh_action_data()
        self.action_page.set_matching_message(message)

    def _open_meeting(self, meeting_id: str) -> None:
        self._refresh_history(meeting_id)
        self._set_page(0)
        self.meetings_page.show_meeting(meeting_id)

    def _meeting_thread_finished(self, thread: QThread) -> None:
        if self._active_thread is thread:
            self._active_thread = None
            self._active_worker = None
        self._finish_pending_close_if_ready()

    def _device_thread_finished(self, thread: QThread) -> None:
        self._discovery_threads.discard(thread)
        self._finish_pending_close_if_ready()

    def _finish_pending_close_if_ready(self) -> None:
        meeting_running = self._active_thread is not None and self._active_thread.isRunning()
        discovery_running = any(thread.isRunning() for thread in self._discovery_threads)
        agent_running = any(thread.isRunning() for thread in self._agent_threads)
        if self._pending_close and not meeting_running and not discovery_running and not agent_running:
            self.close()

    def closeEvent(self, event: QCloseEvent) -> None:
        discovery_running = any(thread.isRunning() for thread in self._discovery_threads)
        agent_running = any(thread.isRunning() for thread in self._agent_threads)
        if (self._active_thread is not None and self._active_thread.isRunning()) or agent_running:
            self._pending_close = True
            if self._active_thread is not None and self._active_thread.isRunning():
                self.live_page.set_status("Uygulama kapanıyor; toplantı sonlandırılıp transkript kaydediliyor…")
            if self._active_worker is not None:
                self._active_worker.request_stop()
            if self._agent_query_thread is not None:
                worker = self._agent_workers.get(self._agent_query_thread)
                if worker is not None and hasattr(worker, "request_stop"):
                    worker.request_stop()
            event.ignore()
            return
        if discovery_running:
            self._pending_close = True
            event.ignore()
            return
        event.accept()

