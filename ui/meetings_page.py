"""Tarih bazlı toplantı geçmişi ve analiz ayrıntıları."""

from __future__ import annotations

from datetime import date
from typing import Any

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QPushButton,
    QScrollArea,
    QSplitter,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from data_access.meeting_repository import MeetingRecord
from services.reporting_service import format_status
from ui.common import as_list, card, display_value, empty_state, label


def _date_label(value: Any) -> str:
    months = (
        "Ocak", "Şubat", "Mart", "Nisan", "Mayıs", "Haziran",
        "Temmuz", "Ağustos", "Eylül", "Ekim", "Kasım", "Aralık",
    )
    if hasattr(value, "year") and hasattr(value, "month") and hasattr(value, "day"):
        return f"{value.day} {months[value.month - 1]} {value.year}"
    return "Tarih belirtilmedi"


def _weekday_label(value: Any) -> str:
    weekdays = ("Pazartesi", "Salı", "Çarşamba", "Perşembe", "Cuma", "Cumartesi", "Pazar")
    try:
        return weekdays[value.weekday()]
    except (AttributeError, IndexError):
        return ""


def _history_duration(seconds: Any) -> str:
    if isinstance(seconds, bool) or not isinstance(seconds, (int, float)) or seconds < 0:
        return "Süre belirtilmedi"
    total = int(seconds)
    hours, remainder = divmod(total, 3600)
    minutes, seconds_part = divmod(remainder, 60)
    if hours:
        return f"{hours} sa {minutes} dk {seconds_part} sn"
    if minutes:
        return f"{minutes} dk {seconds_part} sn"
    return f"{seconds_part} sn"


def _status_label(value: str) -> str:
    return {
        "completed": "Tamamlandı",
        "completed_partial": "Kısmi tamamlandı",
        "completed_no_transcript": "Transkript alınamadı",
        "completed_incomplete_transcript": "Transkript eksik",
        "failed": "Başarısız",
        "failed_partial": "Kısmi, başarısız",
        "recording": "Kayıt devam ediyor",
        "running": "Analiz ediliyor",
        "analyzing": "Analiz ediliyor",
        "not_run": "Çalıştırılmadı",
        "not_started": "Başlatılmadı",
        "connecting": "Bağlanıyor",
    }.get(value, value)


class MeetingsPage(QWidget):
    newMeetingRequested = Signal()
    meetingSelected = Signal(str)
    reanalyzeMeetingRequested = Signal(str)

    def __init__(self, meetings: list[MeetingRecord]) -> None:
        super().__init__()
        self.meetings = meetings
        self.current_meeting: MeetingRecord | None = None
        self.analysis_retry_button: QPushButton | None = None
        self.analysis_retry_status_label: QLabel | None = None

        outer = QVBoxLayout(self)
        outer.setContentsMargins(24, 20, 24, 22)
        header = QHBoxLayout()
        title = label("Toplantılar", "pageTitle")
        subtitle = label("Toplantı geçmişi ve analiz sonuçları", "muted")
        title_box = QVBoxLayout()
        title_box.addWidget(title)
        title_box.addWidget(subtitle)
        header.addLayout(title_box)
        header.addStretch(1)
        new_button = QPushButton("＋  Yeni toplantı")
        new_button.setObjectName("primaryButton")
        new_button.clicked.connect(self.newMeetingRequested.emit)
        header.addWidget(new_button)
        outer.addLayout(header)

        splitter = QSplitter(Qt.Orientation.Horizontal)
        splitter.setChildrenCollapsible(False)
        splitter.addWidget(self._build_history())
        self.details = QWidget()
        self.details_layout = QVBoxLayout(self.details)
        self.details_layout.setContentsMargins(16, 0, 0, 0)
        splitter.addWidget(self.details)
        splitter.setSizes([310, 850])
        outer.addWidget(splitter, 1)

        self._render_history(self.meetings)
        if self.meetings:
            self.history.setCurrentRow(1 if self.history.count() > 1 else 0)
        else:
            self._show_empty_details()

    def update_meetings(self, meetings: list[MeetingRecord], selected_id: str | None = None) -> None:
        self.meetings = meetings
        if selected_id:
            self.search.blockSignals(True)
            self.search.clear()
            self.search.blockSignals(False)
        self._render_history(meetings)
        target = selected_id or (meetings[0].meeting_id if meetings else None)
        selected_row = None
        if target:
            for row in range(self.history.count()):
                item = self.history.item(row)
                if item.data(Qt.ItemDataRole.UserRole) == target:
                    selected_row = row
                    break
        if selected_row is not None:
            self.history.blockSignals(True)
            self.history.setCurrentRow(selected_row)
            self.history.blockSignals(False)
            self.show_meeting(target)
        else:
            self.history.setCurrentRow(-1)
            self._show_empty_details()

    def _build_history(self) -> QWidget:
        sidebar = QFrame()
        sidebar.setObjectName("sidebar")
        layout = QVBoxLayout(sidebar)
        layout.setContentsMargins(14, 14, 14, 14)
        layout.addWidget(label("Toplantı geçmişi", "sectionTitle"))
        self.search = QLineEdit()
        self.search.setPlaceholderText("Toplantılarda ara…")
        self.search.textChanged.connect(self._filter_history)
        layout.addWidget(self.search)
        self.history = QListWidget()
        self.history.setWordWrap(True)
        self.history.setTextElideMode(Qt.TextElideMode.ElideRight)
        self.history.currentItemChanged.connect(self._select_item)
        layout.addWidget(self.history, 1)
        return sidebar

    def _render_history(self, meetings: list[MeetingRecord]) -> None:
        self.history.clear()
        if not meetings:
            item = QListWidgetItem("Henüz kayıtlı toplantı yok")
            item.setFlags(Qt.ItemFlag.NoItemFlags)
            self.history.addItem(item)
            return

        ordered = sorted(
            meetings,
            key=lambda meeting: (meeting.meeting_date or date.min, meeting.start_time or ""),
            reverse=True,
        )
        counts: dict[Any, int] = {}
        for meeting in ordered:
            counts[meeting.meeting_date] = counts.get(meeting.meeting_date, 0) + 1
        last_date = None
        for meeting in ordered:
            if meeting.meeting_date != last_date:
                weekday = _weekday_label(meeting.meeting_date)
                heading_text = _date_label(meeting.meeting_date)
                if weekday:
                    heading_text += f" · {weekday}"
                heading_text += f" · {counts[meeting.meeting_date]} toplantı"
                heading = QListWidgetItem(heading_text)
                heading.setFlags(Qt.ItemFlag.NoItemFlags)
                heading.setForeground(QColor("#737b8d"))
                self.history.addItem(heading)
                last_date = meeting.meeting_date
            available_width = max(100, self.history.viewport().width() - 34)
            display_title = self.history.fontMetrics().elidedText(
                ("TEST · " if meeting.is_synthetic else "") + meeting.title,
                Qt.TextElideMode.ElideRight, available_width
            )
            item = QListWidgetItem(
                f"{display_title}\n{meeting.start_time or 'Saat belirtilmedi'} · "
                f"{_history_duration(meeting.duration_seconds)}"
            )
            item.setData(Qt.ItemDataRole.UserRole, meeting.meeting_id)
            item.setToolTip(meeting.title)
            self.history.addItem(item)

    def _filter_history(self, text: str) -> None:
        query = text.strip().casefold()
        visible: list[MeetingRecord] = []
        for meeting in self.meetings:
            if query in meeting.title.casefold():
                visible.append(meeting)
        self._render_history(visible)
        for row in range(self.history.count()):
            item = self.history.item(row)
            if item.data(Qt.ItemDataRole.UserRole):
                self.history.setCurrentItem(item)
                break
        if not visible:
            self.current_meeting = None
            self._show_empty_details("Eşleşen toplantı bulunamadı", "Arama ifadesini değiştirebilirsiniz.")

    def set_analysis_retry_busy(self, meeting_id: str, busy: bool) -> None:
        if self.current_meeting is None or self.current_meeting.meeting_id != meeting_id:
            return
        if self.analysis_retry_button is not None:
            self.analysis_retry_button.setEnabled(not busy)
            self.analysis_retry_button.setText("Analiz ediliyor…" if busy else "Analizi yeniden dene")
        if busy and self.analysis_retry_status_label is not None:
            self.analysis_retry_status_label.setText("Kayıtlı nihai transkript analiz ediliyor…")

    def set_analysis_retry_status(self, meeting_id: str, text: str) -> None:
        if self.current_meeting is None or self.current_meeting.meeting_id != meeting_id:
            return
        if self.analysis_retry_status_label is not None:
            self.analysis_retry_status_label.setText(text)

    def _select_item(self, current: QListWidgetItem | None, _previous: QListWidgetItem | None) -> None:
        if current is None:
            return
        meeting_id = current.data(Qt.ItemDataRole.UserRole)
        if not meeting_id:
            return
        meeting = next((entry for entry in self.meetings if entry.meeting_id == meeting_id), None)
        if meeting:
            self.show_meeting(meeting.meeting_id)

    def show_meeting(self, meeting_id: str) -> None:
        meeting = next((entry for entry in self.meetings if entry.meeting_id == meeting_id), None)
        if meeting is None:
            return
        self.current_meeting = meeting
        self.meetingSelected.emit(meeting_id)
        self._clear_details()

        header = QHBoxLayout()
        heading_box = QVBoxLayout()
        heading_box.addWidget(label(meeting.title, "pageTitle"))
        badges = " · ".join((
            _date_label(meeting.meeting_date),
            meeting.start_time or "Saat belirtilmedi",
            meeting.duration or "Süre belirtilmedi",
            meeting.meeting_type or "Tür belirtilmedi",
        ))
        if meeting.session_status:
            badges += f" · Oturum: {_status_label(meeting.session_status)}"
        if meeting.analysis_status:
            badges += f" · Analiz: {_status_label(meeting.analysis_status)}"
        heading_box.addWidget(label(badges, "muted"))
        header.addLayout(heading_box)
        header.addStretch(1)
        if meeting.is_synthetic:
            header.addWidget(label("Sentetik test verisi", "muted"))
        has_final_transcript = any(segment.get("is_final") for segment in meeting.transcript_segments)
        if meeting.analysis_status == "failed" and has_final_transcript:
            self.analysis_retry_button = QPushButton("Analizi yeniden dene")
            self.analysis_retry_button.clicked.connect(
                lambda _checked=False, key=meeting.meeting_id: self.reanalyzeMeetingRequested.emit(key)
            )
            header.addWidget(self.analysis_retry_button)
        self.details_layout.addLayout(header)
        if meeting.analysis_status == "failed" and meeting.analysis_error:
            error_label = label(f"Analiz başarısız: {meeting.analysis_error}")
            error_label.setStyleSheet("color:#a32727;")
            self.analysis_retry_status_label = error_label
            self.details_layout.addWidget(error_label)

        tabs = QTabWidget()
        tabs.addTab(self._overview_tab(meeting), "Özet")
        tabs.addTab(self._transcript_tab(meeting), "Transkript")
        tabs.addTab(self._actions_tab(meeting), "Aksiyonlar")
        tabs.addTab(self._notes_tab(meeting), "Kararlar ve notlar")
        self.details_layout.addWidget(tabs, 1)

    def _clear_details(self) -> None:
        self.analysis_retry_button = None
        self.analysis_retry_status_label = None
        while self.details_layout.count():
            item = self.details_layout.takeAt(0)
            widget = item.widget()
            if widget:
                widget.hide()
                widget.setParent(None)
                widget.deleteLater()
            child_layout = item.layout()
            if child_layout is not None:
                self._clear_layout(child_layout)
                child_layout.setParent(None)
                child_layout.deleteLater()

    @classmethod
    def _clear_layout(cls, layout: Any) -> None:
        while layout.count():
            item = layout.takeAt(0)
            widget = item.widget()
            child_layout = item.layout()
            if widget is not None:
                widget.hide()
                widget.setParent(None)
                widget.deleteLater()
            elif child_layout is not None:
                cls._clear_layout(child_layout)
                child_layout.setParent(None)
                child_layout.deleteLater()

    def _scrollable(self) -> tuple[QScrollArea, QVBoxLayout]:
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        body = QWidget()
        layout = QVBoxLayout(body)
        layout.setContentsMargins(3, 10, 8, 14)
        layout.setSpacing(12)
        scroll.setWidget(body)
        return scroll, layout

    def _overview_tab(self, meeting: MeetingRecord) -> QWidget:
        content, layout = self._scrollable()
        analysis = meeting.analysis
        summary, summary_layout = card()
        summary_layout.addWidget(label("Yönetici özeti", "sectionTitle"))
        summary_layout.addWidget(label(str(analysis.get("executive_summary") or "Özet bulunmuyor.")))
        layout.addWidget(summary)

        counts = [
            ("Aksiyonlar", len(as_list(analysis.get("action_items")))),
            ("Kararlar", len(as_list(analysis.get("decisions")))),
            ("Tamamlanan işler", len(as_list(analysis.get("completed_work")))),
            ("Engeller", len(as_list(analysis.get("blockers")))),
            ("Riskler", len(as_list(analysis.get("risks")))),
            ("Açık sorular", len(as_list(analysis.get("open_questions")))),
            ("Transkripsiyon uyarıları", len(as_list(analysis.get("transcription_warnings")))),
        ]
        grid = QGridLayout()
        grid.setHorizontalSpacing(10)
        grid.setVerticalSpacing(10)
        for index, (name, count) in enumerate(counts):
            tile, tile_layout = card(spacing=5)
            tile_layout.addWidget(label(str(count), "pageTitle"))
            tile_layout.addWidget(label(name, "muted"))
            grid.addWidget(tile, index // 4, index % 4)
        layout.addLayout(grid)

        actions = as_list(analysis.get("action_items"))
        completed_statuses = {"completed", "tamamlandı"}
        inactive_statuses = completed_statuses | {"cancelled", "canceled", "iptal edildi"}
        completed_actions = [item for item in actions if str(item.get("status", "")).casefold() in completed_statuses]
        draft_actions = [item for item in actions if item not in completed_actions and (item.get("requires_confirmation") or str(item.get("status", "")).casefold() in {"draft", "taslak"})]
        planned_actions = [item for item in actions if item not in draft_actions and item not in completed_actions and str(item.get("status", "")).casefold() not in inactive_statuses]
        action_card, action_layout = card()
        action_layout.addWidget(label("Aksiyon ayrıntıları", "sectionTitle"))
        for section_title, entries, status_text in (
            ("Onay bekleyen taslaklar", draft_actions, "Taslak · kullanıcı onayı gerekli"),
            ("Planlanan / onaylanmış", planned_actions, "Planlandı"),
            ("Tamamlanan aksiyonlar", completed_actions, "Tamamlandı"),
        ):
            if entries:
                action_layout.addWidget(label(section_title, "muted"))
                for item in entries:
                    action_layout.addWidget(label(str(item.get("action_title") or "Aksiyon"), "sectionTitle"))
                    if item.get("description"):
                        action_layout.addWidget(label(str(item["description"])))
                    action_layout.addWidget(label(
                        f"Sorumlu: {display_value(item.get('owner'))} · "
                        f"Termin: {display_value(item.get('due_date'))} · Durum: "
                        f"{status_text if item in draft_actions or item in completed_actions else format_status(item.get('status') or status_text)}",
                        "muted",
                    ))
        if not actions:
            action_layout.addWidget(label("Aksiyon kaydı yok.", "muted"))
        layout.addWidget(action_card)

        topics = as_list(analysis.get("key_topics"))
        topic_card, topic_layout = card()
        topic_layout.addWidget(label("Öne çıkan konular", "sectionTitle"))
        if topics:
            for topic in topics:
                topic_layout.addWidget(label(str(topic.get("title", "Konu")), "sectionTitle"))
                topic_layout.addWidget(label(str(topic.get("description", ""))))
        else:
            topic_layout.addWidget(label("Konu çıkarımı bulunmuyor.", "muted"))
        layout.addWidget(topic_card)

        work = as_list(analysis.get("completed_work"))
        work_card, work_layout = card()
        work_layout.addWidget(label("Tamamlanan işler", "sectionTitle"))
        if work:
            for item in work:
                work_layout.addWidget(label(f"• {item.get('title', 'Tamamlanan iş')}: {item.get('description', '')}"))
        else:
            work_layout.addWidget(label("Tamamlanan iş bildirilmemiş.", "muted"))
        layout.addWidget(work_card)
        layout.addStretch(1)
        return content

    def _transcript_tab(self, meeting: MeetingRecord) -> QWidget:
        content, layout = self._scrollable()
        final_segments = sorted(
            meeting.transcript_segments,
            key=lambda segment: float(segment.get("timestamp_seconds", 0.0)),
        )
        interim_segments = meeting.interim_transcripts or {}
        if interim_segments:
            interim_panel, interim_layout = card()
            interim_layout.addWidget(label("Son ara transkripsiyonlar · geçici, analize dahil edilmedi", "sectionTitle"))
            for source, segment in interim_segments.items():
                source_name = "Ben / MIC" if source == "MIC" else "Sistem sesi / SYSTEM" if source == "SYSTEM" else source
                try:
                    seconds = float(segment.get("timestamp_seconds", 0.0))
                    time_text = f"{int(seconds // 60):02d}:{int(seconds % 60):02d}"
                except (TypeError, ValueError):
                    time_text = "zaman belirtilmedi"
                interim_layout.addWidget(label(f"[{time_text} · API yanıtı] {source_name}: {segment.get('text', '')}"))
            layout.addWidget(interim_panel)

        if final_segments:
            transcript, transcript_layout = card()
            transcript_layout.addWidget(label("Nihai transkript", "sectionTitle"))
            transcript_layout.addWidget(label(
                "Zamanlar API yanıtının alındığı zamanı gösterir; kesin konuşma başlangıcı değildir.",
                "muted",
            ))
            for segment in final_segments:
                source = str(segment.get("source", ""))
                source_name = "Ben / MIC" if source == "MIC" else "Sistem sesi / SYSTEM" if source == "SYSTEM" else source
                try:
                    seconds = float(segment.get("timestamp_seconds", 0.0))
                    time_text = f"{int(seconds // 60):02d}:{int(seconds % 60):02d}"
                except (TypeError, ValueError):
                    time_text = "zaman belirtilmedi"
                transcript_layout.addWidget(label(
                    f"[{time_text} · API yanıtı] {source_name}: {segment.get('text', '')}"
                ))
            layout.addWidget(transcript)

        notice, notice_layout = card()
        if final_segments:
            notice_layout.addWidget(label("Analiz kanıt alıntıları", "sectionTitle"))
            notice_layout.addWidget(label("Aşağıdaki kısa alıntılar, analiz çıkarımlarını kaynaklarına bağlar.", "muted"))
        else:
            notice_layout.addWidget(label("Tam transkript mevcut değil", "sectionTitle"))
            notice_layout.addWidget(label(
                "Bu sentetik analiz dosyasında yalnızca analiz sonuçları ve bunları destekleyen alıntılar var. "
                "Aşağıdaki alıntılar tam konuşma dökümü değildir.", "muted"
            ))
        layout.addWidget(notice)

        analysis = meeting.analysis
        quote_items: list[dict[str, Any]] = []
        for category in ("key_topics", "decisions", "action_items", "completed_work", "risks", "blockers", "open_questions"):
            for entry in as_list(analysis.get(category)):
                quote = entry.get("evidence_quote")
                if quote:
                    quote_items.append(entry)

        if not quote_items:
            layout.addWidget(empty_state("Kanıt alıntısı yok", "Bu analizde gösterilecek kaynak alıntısı bulunmuyor."))
        for entry in quote_items:
            evidence, evidence_layout = card(spacing=7)
            evidence_layout.addWidget(label(str(entry.get("evidence_quote"))))
            ids = entry.get("source_segment_ids")
            if isinstance(ids, list):
                source_labels = []
                for segment_id in ids:
                    source = str(segment_id).split("-", 1)[0].upper()
                    source_labels.append(f"{segment_id} ({'Ben / MIC' if source == 'MIC' else 'Sistem sesi / SYSTEM' if source == 'SYSTEM' else 'Kaynak'})")
                evidence_layout.addWidget(label("Kaynak: " + ", ".join(source_labels), "muted"))
            layout.addWidget(evidence)
        layout.addStretch(1)
        return content

    def _actions_tab(self, meeting: MeetingRecord) -> QWidget:
        content, layout = self._scrollable()
        analysis = meeting.analysis
        self._add_entry_group(layout, "Aksiyon maddeleri", as_list(analysis.get("action_items")), action=True)
        self._add_entry_group(layout, "Tamamlanan işler", as_list(analysis.get("completed_work")))
        layout.addStretch(1)
        return content

    def _notes_tab(self, meeting: MeetingRecord) -> QWidget:
        content, layout = self._scrollable()
        analysis = meeting.analysis
        self._add_entry_group(layout, "Kararlar", as_list(analysis.get("decisions")))
        self._add_entry_group(layout, "Engeller", as_list(analysis.get("blockers")))
        self._add_entry_group(layout, "Riskler", as_list(analysis.get("risks")))
        self._add_entry_group(layout, "Açık sorular", as_list(analysis.get("open_questions")))
        self._add_entry_group(layout, "Transkripsiyon uyarıları", as_list(analysis.get("transcription_warnings")))
        layout.addStretch(1)
        return content

    @staticmethod
    def _add_entry_group(layout: QVBoxLayout, title: str, entries: list[dict[str, Any]], action: bool = False) -> None:
        group, group_layout = card()
        group_layout.addWidget(label(title, "sectionTitle"))
        if not entries:
            group_layout.addWidget(label("Bu bölümde kayıt yok.", "muted"))
        for entry in entries:
            heading = entry.get("action_title") or entry.get("title") or "Kayıt"
            group_layout.addWidget(label(str(heading), "sectionTitle"))
            description = entry.get("description")
            if description:
                group_layout.addWidget(label(str(description)))
            if action:
                fields = (
                    ("Sorumlu", display_value(entry.get("owner"))),
                    ("Termin", display_value(entry.get("due_date"))),
                    ("İfade", display_value(entry.get("original_due_date_expression"))),
                    ("Durum", "İnsan onayı bekleyen taslak" if entry.get("requires_confirmation") else format_status(entry.get("status"))),
                )
                group_layout.addWidget(label("   ·   ".join(f"{key}: {value}" for key, value in fields), "muted"))
            if entry.get("evidence_quote"):
                group_layout.addWidget(label(f"Kanıt: “{entry['evidence_quote']}”", "muted"))
        layout.addWidget(group)

    def _show_empty_details(self, title: str = "Toplantı analizi yok", detail: str = "Yeni bir toplantı analizi JSON dosyası eklendiğinde burada görünür.") -> None:
        self._clear_details()
        self.details_layout.addWidget(empty_state(title, detail), 1)

