"""AI Asistan arayüzü ve henüz geliştirilmemiş ürün bölümleri."""

from html import escape
from typing import Any
from PySide6.QtCore import QDate, QUrl, Qt, Signal
from PySide6.QtGui import QTextCursor
from PySide6.QtGui import QTextDocument
from PySide6.QtWidgets import (
    QFrame,
    QCheckBox,
    QComboBox,
    QDateEdit,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QPushButton,
    QTextBrowser,
    QVBoxLayout,
    QWidget,
)

from services.meeting_agent import MeetingAgentResult, PendingActionUpdate
from services.reporting_service import format_date, format_duration, format_owner, format_status
from services.technical_vocabulary import DEFAULT_TERMS, MAX_VOCABULARY_TERMS, TechnicalVocabularyStore, VocabularyError, normalize_terms
from security.gemini_credentials import CredentialManagerStore, GeminiCredentialError, api_key_is_configured
from ui.common import card, empty_state, label


class AssistantPage(QWidget):
    querySubmitted = Signal(str)
    openMeetingRequested = Signal(str)
    actionApprovalRequested = Signal(object)

    def __init__(self) -> None:
        super().__init__()
        self.conversation_history: list[dict[str, str]] = []
        self._proposal_cards: dict[str, tuple[QFrame, QPushButton, QPushButton, QLabel]] = {}
        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 20, 24, 22)
        layout.addWidget(label("AI Asistan", "pageTitle"))
        layout.addWidget(label(
            "Toplantı hafızasından kaynaklı yanıt alabilir, aksiyon değişikliği için onay verebilirsiniz.",
            "muted",
        ))

        suggestions, suggestions_layout = card(spacing=7)
        suggestions_layout.addWidget(label("Örnek sorular", "sectionTitle"))
        suggestion_row = QHBoxLayout()
        self.suggestion_buttons: list[QPushButton] = []
        for text in (
            "Son toplantıda hangi kararlar alındı?",
            "Benim açık aksiyonlarım neler?",
            "Gecikmiş onaylı aksiyon var mı?",
            "Kaynak sistem engeli hangi toplantıda konuşuldu?",
        ):
            button = QPushButton(text)
            button.clicked.connect(lambda _checked=False, value=text: self._send_example(value))
            suggestion_row.addWidget(button)
            self.suggestion_buttons.append(button)
        suggestions_layout.addLayout(suggestion_row)
        layout.addWidget(suggestions)

        self.conversation = QTextBrowser()
        self.conversation.setOpenLinks(False)
        self.conversation.setOpenExternalLinks(False)
        self.conversation.anchorClicked.connect(self._open_reference)
        self.conversation.setMinimumHeight(250)
        self.conversation.setStyleSheet("QTextBrowser { background:#ffffff; border:1px solid #e7e9f0; border-radius:10px; padding:12px; }")
        layout.addWidget(self.conversation, 1)
        self._append_html(
            "<b>MeetingMind AI</b><br>Geçmiş toplantı, karar ve aksiyonlar hakkında soru sorabilirsiniz. "
            "Yanıtlar veritabanındaki kayıtlarla sınırlıdır."
        )

        self.status_label = label("Hazır", "muted")
        layout.addWidget(self.status_label)
        self.proposals_layout = QVBoxLayout()
        self.proposals_layout.setSpacing(8)
        layout.addLayout(self.proposals_layout)

        input_row = QHBoxLayout()
        self.question_input = QLineEdit()
        self.question_input.setPlaceholderText("Toplantı hafızasına bir soru yazın…")
        self.question_input.returnPressed.connect(self._submit)
        self.send_button = QPushButton("Gönder")
        self.send_button.setObjectName("primaryButton")
        self.send_button.clicked.connect(self._submit)
        input_row.addWidget(self.question_input, 1)
        input_row.addWidget(self.send_button)
        layout.addLayout(input_row)

    def _send_example(self, text: str) -> None:
        self.question_input.setText(text)
        self._submit()

    def _submit(self) -> None:
        question = self.question_input.text().strip()
        if question and self.send_button.isEnabled():
            self.question_input.clear()
            self.querySubmitted.emit(question)

    def add_user_message(self, text: str) -> None:
        self.conversation_history.append({"role": "user", "text": text})
        self._append_html(f"<div style='margin-top:12px'><b>Sen</b><br>{_html_text(text)}</div>")

    def set_busy(self, busy: bool, status: str = "") -> None:
        self.send_button.setEnabled(not busy)
        self.question_input.setEnabled(not busy)
        for button in self.suggestion_buttons:
            button.setEnabled(not busy)
        self.status_label.setText(status or ("Agent çalışıyor…" if busy else "Hazır"))

    def show_error(self, value: str | dict[str, Any]) -> None:
        message = str(value.get("message", "AI Asistan isteği tamamlanamadı.")) if isinstance(value, dict) else str(value)
        self._append_html(f"<div style='margin-top:10px;color:#a32727'><b>Asistan</b><br>{_html_text(message)}</div>")
        self.set_busy(False, "İstek tamamlanamadı")

    def show_result(self, result: MeetingAgentResult) -> None:
        answer_html = f"<div style='margin-top:12px'><b>MeetingMind AI</b><br>{_markdown_html(result.answer)}</div>"
        if result.sources:
            links = []
            seen_meetings: set[str] = set()
            for source in result.sources:
                meeting_id = str(source.get("meeting_id", ""))
                if not meeting_id or meeting_id in seen_meetings:
                    continue
                seen_meetings.add(meeting_id)
                title = escape(str(source.get("title", "Toplantı")))
                date_text = escape(str(source.get("date") or "Tarih belirtilmedi"))
                href = f"meetingmind://meeting/{meeting_id}"
                links.append(f"<a href='{escape(href, quote=True)}'>{title} ({date_text})</a>")
            if links:
                answer_html += "<div style='margin-top:6px;color:#737b8d'><b>Kaynak toplantılar:</b> " + " · ".join(links) + "</div>"
        if result.tool_events:
            steps = [
                f"{escape(_tool_label(event.tool_name))} ({event.duration_ms / 1000:.1f} sn)"
                for event in result.tool_events
            ]
            answer_html += "<div style='margin-top:5px;color:#737b8d'><b>İşlem adımları:</b> " + " · ".join(steps) + "</div>"
        if result.token_usage:
            usage = result.token_usage
            answer_html += f"<div style='margin-top:4px;color:#737b8d'>Token: {usage.get('prompt', 0)} girdi · {usage.get('output', 0)} çıktı · {usage.get('total', 0)} toplam</div>"
        self._append_html(answer_html)
        self.conversation_history.append({"role": "assistant", "text": result.answer[:1800]})
        for proposal in result.pending_actions:
            self._add_proposal(proposal)
        self.set_busy(False, f"Yanıt hazır · {result.duration_seconds:.1f} sn · {result.request_count} API isteği · run {result.run_id[:8]}")

    def set_proposal_busy(self, proposal_id: str, busy: bool) -> None:
        item = self._proposal_cards.get(proposal_id)
        if item:
            _card, approve, cancel, status = item
            approve.setEnabled(not busy)
            cancel.setEnabled(not busy)
            if busy:
                status.setText("Onaylanan değişiklik kaydediliyor…")

    def finish_proposal(self, proposal_id: str, success: bool, message: str) -> None:
        item = self._proposal_cards.get(proposal_id)
        if item:
            _card, approve, cancel, status = item
            approve.setEnabled(False)
            cancel.setEnabled(False)
            status.setText(message)
            status.setStyleSheet("color:#24734a;" if success else "color:#a32727;")
        self.status_label.setText(message)

    def _add_proposal(self, proposal: PendingActionUpdate) -> None:
        panel, panel_layout = card(spacing=7)
        panel_layout.addWidget(label("Aksiyon değişikliği · kullanıcı onayı gerekli", "sectionTitle"))
        panel_layout.addWidget(label(
            f"{proposal.action_title} · {proposal.meeting_title}\n"
            f"Mevcut durum: {format_status(proposal.current_status)} → Öneri: {format_status(proposal.proposed_status)}"
        ))
        buttons = QHBoxLayout()
        approve = QPushButton("Onayla")
        approve.setObjectName("primaryButton")
        cancel = QPushButton("İptal")
        status = QLabel("Veritabanı henüz değiştirilmedi.")
        status.setObjectName("muted")
        approve.clicked.connect(lambda _checked=False, value=proposal: self.actionApprovalRequested.emit(value))
        cancel.clicked.connect(lambda _checked=False, key=proposal.proposal_id: self._cancel_proposal(key))
        buttons.addWidget(approve)
        buttons.addWidget(cancel)
        buttons.addWidget(status, 1)
        panel_layout.addLayout(buttons)
        self.proposals_layout.addWidget(panel)
        self._proposal_cards[proposal.proposal_id] = (panel, approve, cancel, status)

    def _cancel_proposal(self, proposal_id: str) -> None:
        item = self._proposal_cards.get(proposal_id)
        if item:
            _card, approve, cancel, status = item
            approve.setEnabled(False)
            cancel.setEnabled(False)
            status.setText("Öneri iptal edildi; veritabanı değiştirilmedi.")

    def _append_html(self, text: str) -> None:
        self.conversation.append(text)
        self.conversation.moveCursor(QTextCursor.MoveOperation.End)

    def _open_reference(self, url: QUrl) -> None:
        if url.scheme() == "meetingmind" and url.host() == "meeting":
            meeting_id = url.path().strip("/")
            if meeting_id:
                self.openMeetingRequested.emit(meeting_id)


def _html_text(text: str) -> str:
    return escape(text).replace("\n", "<br>")


def _markdown_html(text: str) -> str:
    """Qt'nin Markdown ayrıştırıcısıyla biçimlendir; ham model HTML'sini ekleme."""
    document = QTextDocument()
    document.setMarkdown(str(text or ""))
    return document.toHtml()


def _tool_label(name: str) -> str:
    return {
        "search_meeting_history": "Geçmiş araması",
        "get_meeting_details": "Toplantı ayrıntısı",
        "get_open_actions": "Açık aksiyon sorgusu",
        "check_overdue_actions": "Gecikme kontrolü",
        "get_action_history": "Aksiyon geçmişi",
        "update_action_status": "Onay önerisi",
    }.get(name, "Veri sorgusu")


class ReportsPage(QWidget):
    reportRequested = Signal(object)
    evaluationRequested = Signal()
    exportRequested = Signal(str)
    openMeetingRequested = Signal(str)

    def __init__(self) -> None:
        super().__init__()
        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 20, 24, 22)
        layout.addWidget(label("Raporlar", "pageTitle"))
        layout.addWidget(label("Dönem ve toplantı raporları · deterministik ölçümler · CSV, HTML ve PDF", "muted"))

        filters, filters_layout = card(spacing=8)
        row = QHBoxLayout()
        self.type_combo = QComboBox()
        for caption, code in (("Bu hafta", "weekly"), ("Günlük", "daily"), ("Özel tarih aralığı", "custom"), ("Tek toplantı", "meeting"), ("Aksiyon durumu", "action_status")):
            self.type_combo.addItem(caption, code)
        self.start_date = QDateEdit(QDate.currentDate())
        self.start_date.setCalendarPopup(True)
        self.start_date.setDisplayFormat("dd.MM.yyyy")
        self.end_date = QDateEdit(QDate.currentDate())
        self.end_date.setCalendarPopup(True)
        self.end_date.setDisplayFormat("dd.MM.yyyy")
        self.meeting_combo = QComboBox()
        self.status_combo = QComboBox()
        for caption, value in (("Tümü", ""), ("Taslak", "draft"), ("Yapılacak", "todo"), ("Devam ediyor", "in_progress"), ("Engellendi", "blocked"), ("Tamamlandı", "completed"), ("İptal edildi", "cancelled")):
            self.status_combo.addItem(caption, value)
        self.synthetic_check = QCheckBox("Sentetik/test kayıtlarını dahil et")
        self.generate_button = QPushButton("Rapor oluştur")
        self.generate_button.setObjectName("primaryButton")
        self.generate_button.clicked.connect(self._request_report)
        for widget in (self.type_combo, self.start_date, self.end_date, self.meeting_combo, self.status_combo, self.synthetic_check, self.generate_button):
            row.addWidget(widget)
        filters_layout.addLayout(row)
        layout.addWidget(filters)
        self.type_combo.currentIndexChanged.connect(self._update_filter_visibility)
        self._update_filter_visibility()

        self.status_label = label("Rapor henüz oluşturulmadı.", "muted")
        layout.addWidget(self.status_label)
        self.output = QTextBrowser()
        self.output.setOpenLinks(False)
        self.output.setOpenExternalLinks(False)
        self.output.anchorClicked.connect(self._open_link)
        self.output.setStyleSheet("QTextBrowser { background:#ffffff; border:1px solid #e7e9f0; border-radius:10px; padding:12px; }")
        layout.addWidget(self.output, 1)

        actions = QHBoxLayout()
        self.ai_button = QPushButton("AI değerlendirmesi oluştur")
        self.ai_button.clicked.connect(self.evaluationRequested.emit)
        self.ai_button.setEnabled(False)
        actions.addWidget(self.ai_button)
        actions.addStretch(1)
        for caption, kind in (("CSV dışa aktar", "csv"), ("HTML dışa aktar", "html"), ("PDF dışa aktar", "pdf")):
            button = QPushButton(caption)
            button.setEnabled(False)
            button.clicked.connect(lambda _checked=False, value=kind: self.exportRequested.emit(value))
            setattr(self, f"export_{kind}_button", button)
            actions.addWidget(button)
        layout.addLayout(actions)
        self._report: dict[str, Any] | None = None

    def _update_filter_visibility(self, *_args: Any) -> None:
        kind = self.type_combo.currentData()
        self.start_date.setVisible(kind in {"daily", "custom"})
        self.end_date.setVisible(kind == "custom")
        self.meeting_combo.setVisible(kind == "meeting")
        self.status_combo.setVisible(kind == "action_status")

    def set_meetings(self, meetings: list[Any]) -> None:
        current = self.meeting_combo.currentData()
        self.meeting_combo.clear()
        for meeting in meetings:
            meeting_id = getattr(meeting, "meeting_id", None) if not isinstance(meeting, dict) else meeting.get("meeting_id")
            title = getattr(meeting, "title", None) if not isinstance(meeting, dict) else meeting.get("title")
            started = getattr(meeting, "started_at", None) if not isinstance(meeting, dict) else meeting.get("started_at")
            if meeting_id:
                self.meeting_combo.addItem(f"{title or 'Toplantı'} · {started or 'tarih yok'}", str(meeting_id))
        index = self.meeting_combo.findData(current)
        if index >= 0:
            self.meeting_combo.setCurrentIndex(index)

    def _request_report(self) -> None:
        kind = str(self.type_combo.currentData())
        options: dict[str, Any] = {"report_type": kind, "include_synthetic": self.synthetic_check.isChecked()}
        if kind in {"daily", "custom"}:
            options["start_date"] = self.start_date.date().toString("yyyy-MM-dd")
        if kind == "custom":
            options["end_date"] = self.end_date.date().toString("yyyy-MM-dd")
        if kind == "meeting":
            options["meeting_id"] = self.meeting_combo.currentData()
        if kind == "action_status":
            options["action_status"] = self.status_combo.currentData() or None
        self.reportRequested.emit(options)

    def set_busy(self, busy: bool, text: str = "") -> None:
        self.generate_button.setEnabled(not busy)
        self.ai_button.setEnabled(not busy and self._report is not None)
        for kind in ("csv", "html", "pdf"):
            getattr(self, f"export_{kind}_button").setEnabled(not busy and self._report is not None)
        self.status_label.setText(text or ("Rapor hazırlanıyor…" if busy else "Hazır"))

    def set_progress_status(self, text: str) -> None:
        """Worker ilerlemesini gösterirken meşgul durumdaki düğmeleri korur."""
        self.status_label.setText(text)

    def show_report(self, report: dict[str, Any]) -> None:
        self._report = report
        self.set_busy(False)
        self.status_label.setText("Rapor hazır. AI değerlendirmesi yalnızca ayrıca istendiğinde çalışır.")
        self.output.setHtml(self._render_report(report))

    def show_error(self, message: str) -> None:
        self.set_busy(False)
        self.status_label.setText(message)

    def show_evaluation(self, evaluation: dict[str, Any]) -> None:
        if self._report is None:
            return
        self.set_busy(False)
        self._report["ai_evaluation"] = evaluation
        self.status_label.setText("AI değerlendirmesi tamamlandı. Deterministik rapor ve metrikler korundu.")
        self.output.setHtml(self._render_report(self._report))

    def evaluation_failed(self, message: str) -> None:
        self.set_busy(False)
        self.status_label.setText(f"AI değerlendirmesi başarısız oldu: {message} Deterministik rapor kullanılabilir durumda.")

    def report(self) -> dict[str, Any] | None:
        return self._report

    def _open_link(self, url: QUrl) -> None:
        if url.scheme() == "meeting" and url.host():
            self.openMeetingRequested.emit(url.host())

    @staticmethod
    def _render_report(report: dict[str, Any]) -> str:
        esc = lambda value: escape(str(value if value is not None else "Belirtilmedi"), quote=True)
        metric_labels = {
            "meeting_count": "Toplantı sayısı", "total_meeting_duration_seconds": "Bilinen toplam süre",
            "meeting_duration_known_count": "Süresi bilinen toplantı", "meeting_duration_missing_count": "Süresi bilinmeyen toplantı",
            "new_action_count": "Dönemde oluşturulan aksiyon", "completed_action_count_in_period": "Dönem içinde tamamlanan aksiyon",
            "carryover_open_action_count": "Önceki dönemden devreden açık aksiyon",
            "completed_date_unknown_count": "Tamamlanma tarihi bilinmeyen", "current_in_progress_action_count": "Şu an devam eden",
            "current_blocked_action_count": "Şu an engellenen", "current_todo_action_count": "Şu an yapılacak",
            "current_completed_action_count": "Şu an tamamlanan", "current_overdue_action_count": "Bugün itibarıyla geciken",
            "current_pending_draft_count": "Onay bekleyen taslak", "decision_count": "Karar", "completed_work_count": "Tamamlanan çalışma",
            "overdue_pending_draft_count": "Termin geçmiş, onay bekleyen taslak",
            "risk_count": "Risk", "blocker_count": "Engel",
        }
        metrics = "".join(f"<td><b>{esc(metric_labels.get(key, key))}</b><br>{esc(format_duration(value) if key == 'total_meeting_duration_seconds' else value)}</td>" for key, value in report.get("metrics", {}).items())

        def section(title: str, key: str, fields: tuple[str, ...]) -> str:
            rows = []
            for item in report.get(key, []):
                parts = []
                for caption, field in fields:
                    value = item.get(field)
                    if field in {"date", "due_date", "meeting_date"} or field == "changed_at":
                        value = format_date(value, include_time=field == "changed_at")
                    elif field == "duration_seconds":
                        value = format_duration(value)
                    elif field == "owner":
                        value = format_owner(value)
                    elif field == "status":
                        value = format_status(value)
                    parts.append(f"<b>{esc(caption)}:</b> {esc(value)}")
                text = "<br>".join(parts)
                meeting_id = item.get("meeting_id")
                if meeting_id:
                    text += f"<br><a href='meeting://{esc(meeting_id)}'>Toplantıyı aç: {esc(item.get('meeting_title') or 'Toplantı')}</a>"
                rows.append(f"<li>{text}</li>")
            return f"<h2>{esc(title)}</h2><ul>{''.join(rows)}</ul>" if rows else ""

        meetings = section("Toplantılar", "meetings", (("Ad", "title"), ("Tarih", "date"), ("Süre", "duration_seconds"), ("Özet", "executive_summary")))
        new_actions = section("Dönemde oluşturulan aksiyonlar", "new_actions", (("Aksiyon", "action_title"), ("Sorumlu", "owner"), ("Termin", "due_date"), ("Durum", "status")))
        carryover = section("Önceki dönemden devreden açık aksiyonlar", "carryover_open_actions", (("Aksiyon", "action_title"), ("Sorumlu", "owner"), ("Termin", "due_date"), ("Durum", "status")))
        overdue_drafts = section("Termin geçmiş, onay bekleyen taslaklar", "overdue_pending_drafts", (("Aksiyon", "action_title"), ("Sorumlu", "owner"), ("Termin", "due_date"), ("Durum", "status")))
        actions = "" if report.get("report_type") in {"daily", "weekly", "custom"} else section("Aksiyonlar", "actions", (("Aksiyon", "action_title"), ("Açıklama", "description"), ("Sorumlu", "owner"), ("Termin", "due_date"), ("Durum", "status")))
        output = [f"<h1>{esc(report.get('title'))}</h1><p>{esc(report.get('historical_status', {}).get('message'))}</p><table><tr>{metrics}</tr></table>", meetings, new_actions, carryover, overdue_drafts]
        distribution = report.get("current_status_distribution", {})
        output.append("<h2>Rapor kapsamındaki aksiyonların güncel durum dağılımı</h2><ul>" + ("".join(f"<li>{esc(key)}: {esc(value)}</li>" for key, value in distribution.items()) or "<li>Kayıt yok.</li>") + "</ul>")
        output.extend((section("Dönemde tamamlanan aksiyonlar", "period_completed_actions", (("Aksiyon", "action_title"), ("Tarih", "changed_at"), ("Toplantı", "meeting_title"))), section("Tamamlanan işler", "completed_work", (("İş", "title"), ("Açıklama", "description"))), section("Kararlar", "decisions", (("Karar", "title"), ("Açıklama", "description"))), section("Engeller", "blockers", (("Engel", "title"), ("Açıklama", "description"))), section("Riskler", "risks", (("Risk", "title"), ("Açıklama", "description"))), section("Geciken aksiyonlar", "overdue_actions", (("Aksiyon", "action_title"), ("Sorumlu", "owner"), ("Termin", "due_date"))), section("Devam eden işler", "ongoing_work", (("Aksiyon", "action_title"), ("Sorumlu", "owner"), ("Termin", "due_date"))), actions))
        ai = report.get("ai_evaluation")
        if isinstance(ai, dict):
            output.append(f"<h2>AI değerlendirmesi</h2><p>{esc(ai.get('executive_summary'))}</p><p>Bu bölüm öneridir; rapor metrikleri deterministiktir.</p>")
            for title, key in (("Önerilen öncelikler", "recommended_priorities"), ("AI riskler ve engeller", "risks_and_blockers")):
                items = []
                for item in ai.get(key, []):
                    meeting_titles = {str(meeting.get("meeting_id")): str(meeting.get("title") or "Toplantı") for meeting in report.get("meetings", [])}
                    links = " · ".join(f"<a href='meeting://{esc(meeting_id)}'>{esc(meeting_titles.get(str(meeting_id), 'Toplantıyı aç'))}</a>" for meeting_id in item.get("source_meeting_ids", []))
                    items.append(f"<li>{esc(item.get('text'))}<br><small>{links}</small></li>")
                output.append(f"<h2>{esc(title)}</h2><ul>{''.join(items) or '<li>Kayıt yok.</li>'}</ul>")
        output.append("<p><small>Ham transkript dışa aktarılmaz. Rapor yine de hassas toplantı bilgileri içerebilir.</small></p>")
        return "<html><meta charset='utf-8'><body style='font:14px Segoe UI,Arial;color:#202638'>" + "".join(output) + "</body></html>"


class SettingsPage(QWidget):
    def __init__(self) -> None:
        super().__init__()
        self.vocabulary_store = TechnicalVocabularyStore()
        try:
            self.credential_store: CredentialManagerStore | None = CredentialManagerStore()
            self._credential_store_error: str | None = None
        except GeminiCredentialError as exc:
            self.credential_store = None
            self._credential_store_error = str(exc)
        try:
            vocabulary = self.vocabulary_store.load()
            initial_status = "Değişiklikler yeni toplantılarda kullanılır."
        except VocabularyError as exc:
            vocabulary = {"enabled": True, "terms": list(DEFAULT_TERMS)}
            initial_status = str(exc)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 20, 24, 22)
        layout.addWidget(label("Ayarlar", "pageTitle"))
        panel, panel_layout = card()
        panel_layout.addWidget(label("Yerel uygulama", "sectionTitle"))
        panel_layout.addWidget(label(
            "API anahtarı bu ekranda okunmaz veya gösterilmez. Ses aygıtları her yeni toplantı formunda seçilir. "
            "Teknik terim sözlüğü aşağıdaki bölümden kalıcı olarak yönetilir.", "muted"
        ))
        layout.addWidget(panel)

        api_panel, api_layout = card(spacing=9)
        api_layout.addWidget(label("Gemini API yapılandırması", "sectionTitle"))
        api_layout.addWidget(label(
            "Anahtar Windows Credential Manager'da kullanıcıya özel saklanır; ekranda veya loglarda "
            "gösterilmez. Anahtarı kaydetmek API erişimini doğrulamaz.", "muted"
        ))
        self.api_key_status = label("", "muted")
        api_layout.addWidget(self.api_key_status)
        self.api_key_input = QLineEdit()
        self.api_key_input.setEchoMode(QLineEdit.EchoMode.Password)
        self.api_key_input.setPlaceholderText("Yeni Gemini API anahtarı")
        self.api_key_input.setAccessibleName("Maskeli Gemini API anahtarı")
        api_layout.addWidget(self.api_key_input)
        api_buttons = QHBoxLayout()
        self.save_api_key_button = QPushButton("Kaydet / değiştir")
        self.remove_api_key_button = QPushButton("Credential Manager'dan kaldır")
        api_buttons.addWidget(self.save_api_key_button)
        api_buttons.addWidget(self.remove_api_key_button)
        api_layout.addLayout(api_buttons)
        api_link = label(
            "<a href='https://aistudio.google.com/app/apikey'>Google AI Studio'dan yetkili API anahtarı edinin</a>",
            "muted",
        )
        api_link.setOpenExternalLinks(True)
        api_layout.addWidget(api_link)
        layout.addWidget(api_panel)
        self.save_api_key_button.clicked.connect(self._save_api_key)
        self.remove_api_key_button.clicked.connect(self._remove_api_key)
        self._refresh_api_key_status()

        vocab_panel, vocab_layout = card(spacing=9)
        vocab_layout.addWidget(label("Teknik Terim Sözlüğü", "sectionTitle"))
        vocab_layout.addWidget(label(
            "Sözlüğü etkinleştirdiğinizde listedeki kurum içi ve teknik terimler MIC ve SYSTEM "
            "transkripsiyon oturumları için Gemini API'ye gönderilir. Yeni toplantılarda geçerli olur; "
            "önceki kayıtlar değiştirilmez.", "muted"
        ))
        self.vocabulary_enabled = QCheckBox("Teknik terim sözlüğünü kullan")
        self.vocabulary_enabled.setChecked(vocabulary["enabled"])
        vocab_layout.addWidget(self.vocabulary_enabled)
        self.vocabulary_list = QListWidget()
        self.vocabulary_list.setMaximumHeight(300)
        self.vocabulary_list.setToolTip("Düzenlemek için bir terime çift tıklayın.")
        self._populate_vocabulary(vocabulary["terms"])
        vocab_layout.addWidget(self.vocabulary_list)
        edit_row = QHBoxLayout()
        self.vocabulary_input = QLineEdit()
        self.vocabulary_input.setPlaceholderText("Yeni teknik terim")
        self.add_term_button = QPushButton("Terim ekle")
        self.remove_term_button = QPushButton("Seçileni sil")
        self.save_terms_button = QPushButton("Sözlüğü kaydet")
        self.add_term_button.clicked.connect(self._add_vocabulary_term)
        self.remove_term_button.clicked.connect(self._remove_vocabulary_term)
        self.save_terms_button.clicked.connect(self._save_vocabulary)
        edit_row.addWidget(self.vocabulary_input, 1)
        edit_row.addWidget(self.add_term_button)
        edit_row.addWidget(self.remove_term_button)
        edit_row.addWidget(self.save_terms_button)
        vocab_layout.addLayout(edit_row)
        self.vocabulary_status = label(initial_status, "muted")
        vocab_layout.addWidget(self.vocabulary_status)
        layout.addWidget(vocab_panel)
        self.vocabulary_enabled.toggled.connect(self._save_vocabulary)
        layout.addStretch(1)

    def _refresh_api_key_status(self, message: str | None = None) -> None:
        if self._credential_store_error:
            self.api_key_status.setText(self._credential_store_error)
            self.save_api_key_button.setEnabled(False)
            self.remove_api_key_button.setEnabled(False)
            return
        try:
            configured = api_key_is_configured()
        except GeminiCredentialError as exc:
            self.api_key_status.setText(str(exc))
            return
        status = "Tanımlı" if configured else "Tanımlı değil"
        self.api_key_status.setText(message or f"API anahtarı: {status}.")
        self.remove_api_key_button.setEnabled(configured)

    def _save_api_key(self, *_args: Any) -> None:
        value = self.api_key_input.text()
        try:
            if self.credential_store is None:
                raise GeminiCredentialError(self._credential_store_error or "Güvenli anahtar deposu kullanılamıyor.")
            self.credential_store.save_key(value)
        except GeminiCredentialError as exc:
            self._refresh_api_key_status(str(exc))
            return
        finally:
            self.api_key_input.clear()
        self._refresh_api_key_status("API anahtarı güvenli depoya kaydedildi. Erişim henüz doğrulanmadı.")

    def _remove_api_key(self, *_args: Any) -> None:
        try:
            if self.credential_store is None:
                raise GeminiCredentialError(self._credential_store_error or "Güvenli anahtar deposu kullanılamıyor.")
            self.credential_store.remove_key()
        except GeminiCredentialError as exc:
            self._refresh_api_key_status(str(exc))
            return
        self._refresh_api_key_status(
            "Credential Manager kaydı kaldırıldı. Geliştirme modunda .env ayarı ayrıca etkin olabilir."
        )

    def _populate_vocabulary(self, terms: list[str]) -> None:
        self.vocabulary_list.blockSignals(True)
        self.vocabulary_list.clear()
        for term in terms:
            item = QListWidgetItem(term)
            item.setFlags(item.flags() | Qt.ItemFlag.ItemIsEditable)
            self.vocabulary_list.addItem(item)
        self.vocabulary_list.blockSignals(False)

    def _current_terms(self) -> list[str]:
        return [self.vocabulary_list.item(index).text() for index in range(self.vocabulary_list.count())]

    def _add_vocabulary_term(self) -> None:
        term = self.vocabulary_input.text().strip()
        if not term:
            self.vocabulary_status.setText("Boş terim eklenemez.")
            return
        try:
            terms = normalize_terms([*self._current_terms(), term])
        except VocabularyError as exc:
            self.vocabulary_status.setText(str(exc))
            return
        if len(terms) == self.vocabulary_list.count():
            self.vocabulary_status.setText("Bu terim sözlükte zaten bulunuyor.")
            return
        self._populate_vocabulary(terms)
        self.vocabulary_input.clear()
        self._save_vocabulary()

    def _remove_vocabulary_term(self) -> None:
        row = self.vocabulary_list.currentRow()
        if row >= 0:
            self.vocabulary_list.takeItem(row)
            self._save_vocabulary()
        else:
            self.vocabulary_status.setText("Silmek için önce bir terim seçin.")

    def _save_vocabulary(self, *_args: Any) -> None:
        try:
            terms = normalize_terms(self._current_terms())
            saved = self.vocabulary_store.save(terms, enabled=self.vocabulary_enabled.isChecked())
        except VocabularyError as exc:
            self.vocabulary_status.setText(str(exc))
            return
        self._populate_vocabulary(saved["terms"])
        self.vocabulary_status.setText(
            f"Sözlük kaydedildi: {len(saved['terms'])}/{MAX_VOCABULARY_TERMS} terim. "
            + ("Yeni toplantılara eklenecek." if saved["enabled"] else "Yeni toplantılarda kullanılmayacak.")
        )

