"""Aksiyonlar ve toplantılar arası AI önerileri için kompakt merkez."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QSizePolicy,
    QScrollArea,
    QTabWidget,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from data_access.meeting_repository import MeetingRecord
from services.reporting_service import format_date
from ui.common import card, display_value, empty_state, label


class ActionCenterPage(QWidget):
    openMeetingRequested = Signal(str)
    proposalDecisionRequested = Signal(str, bool)
    retryReconciliationRequested = Signal(str, bool)
    newActionApprovalRequested = Signal(str)
    syntheticVisibilityChanged = Signal(bool)

    def __init__(
        self,
        meetings: list[MeetingRecord],
        actions: list[dict[str, Any]],
        proposals: list[dict[str, Any]] | None = None,
        reconciliation_runs: list[dict[str, Any]] | None = None,
    ) -> None:
        super().__init__()
        self.meetings = list(meetings)
        self.include_synthetic = False
        self.actions = list(actions)
        self.proposals = list(proposals or [])
        self.reconciliation_runs = list(reconciliation_runs or [])
        self._proposal_buttons: dict[str, tuple[QPushButton, QPushButton]] = {}
        self._history_dialog: QDialog | None = None

        outer = QVBoxLayout(self)
        outer.setContentsMargins(24, 18, 24, 18)
        outer.setSpacing(10)

        header = QHBoxLayout()
        header.addWidget(label("Aksiyon Merkezi", "pageTitle"), 1)
        self.history_button = QPushButton("İşlem geçmişi")
        self.history_button.clicked.connect(self._show_history_dialog)
        header.addWidget(self.history_button)
        outer.addLayout(header)

        self.counters_layout = QHBoxLayout()
        self.counters_layout.setSpacing(8)
        self.counter_labels: dict[str, QLabel] = {}
        for key, title in (
            ("pending", "Onay bekleyen"),
            ("planned", "Yapılacak"),
            ("ongoing", "Devam eden"),
            ("completed", "Tamamlanan"),
        ):
            counter_card, counter_layout = card(spacing=2)
            counter_card.setMinimumHeight(56)
            counter_card.setMaximumHeight(72)
            counter_layout.setContentsMargins(10, 7, 10, 7)
            counter_layout.addWidget(label(title, "muted"))
            value = label("0", "sectionTitle")
            self.counter_labels[key] = value
            counter_layout.addWidget(value)
            self.counters_layout.addWidget(counter_card, 1)
        outer.addLayout(self.counters_layout)

        self.tabs = QTabWidget()
        self.tabs.setDocumentMode(True)
        self.actions_tab = QWidget()
        self.matching_tab = QWidget()
        self.tabs.addTab(self.actions_tab, "Aksiyonlar")
        self.tabs.addTab(self.matching_tab, "AI Eşleştirme Önerileri")
        self.tabs.setCurrentWidget(self.actions_tab)
        outer.addWidget(self.tabs, 1)

        self._build_actions_tab()
        self._build_matching_tab()
        self._connect_filters()
        self._refresh_owner_filter()
        self._refresh_counters()
        self._refresh_meeting_selector()
        self._render_actions()
        self._render_matching()

    def _build_actions_tab(self) -> None:
        layout = QVBoxLayout(self.actions_tab)
        layout.setContentsMargins(0, 8, 0, 0)
        layout.setSpacing(8)

        filters = QGridLayout()
        filters.setHorizontalSpacing(10)
        filters.setVerticalSpacing(5)
        self.status_filter = self._make_filter(
            "Durum", ["Tümü", "Onay bekleyen", "Taslak", "Yapılacak", "Devam ediyor", "Engellendi", "Tamamlandı", "İptal edildi"]
        )
        self.owner_filter = self._make_filter("Sorumlu", ["Tümü", "Ben", "Ahmet", "Atanmamış"])
        self.due_filter = self._make_filter("Termin", ["Tümü", "Termin var", "Termin yok"])
        self.date_filter = self._make_filter("Toplantı tarihi", ["Tümü"])
        self.meeting_filter = self._make_filter("Toplantı", ["Tümü"])
        for column, (hint, combo) in enumerate((
            ("Durum", self.status_filter), ("Sorumlu", self.owner_filter), ("Termin", self.due_filter),
        )):
            filters.addWidget(self._filter_field(hint, combo), 0, column)
        filters.addWidget(self._filter_field("Toplantı tarihi", self.date_filter), 1, 0)
        filters.addWidget(self._filter_field("Toplantı", self.meeting_filter), 1, 1)
        self.include_synthetic_checkbox = QCheckBox("Sentetik test toplantılarını dahil et")
        self.include_synthetic_checkbox.setChecked(False)
        self.include_synthetic_checkbox.toggled.connect(self._synthetic_visibility_changed)
        filters.addWidget(self.include_synthetic_checkbox, 1, 2)
        layout.addLayout(filters)

        self.items_scroll = QScrollArea()
        self.items_scroll.setWidgetResizable(True)
        self.items_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.items_host = QWidget()
        self.items_layout = QVBoxLayout(self.items_host)
        self.items_layout.setContentsMargins(2, 5, 8, 8)
        self.items_layout.setSpacing(7)
        self.items_scroll.setWidget(self.items_host)
        layout.addWidget(self.items_scroll, 1)

    def _build_matching_tab(self) -> None:
        layout = QVBoxLayout(self.matching_tab)
        layout.setContentsMargins(0, 8, 0, 0)
        layout.setSpacing(8)
        selection = QHBoxLayout()
        selection.addWidget(label("Toplantı", "muted"))
        self.meeting_selector = QComboBox()
        self.meeting_selector.setMinimumWidth(180)
        self.meeting_selector.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        selection.addWidget(self.meeting_selector, 1)
        self.match_button = QPushButton("Aksiyonları eşleştir")
        self.match_button.setObjectName("primaryButton")
        self.match_button.clicked.connect(self._request_reconciliation)
        selection.addWidget(self.match_button)
        layout.addLayout(selection)

        self.matching_status = label("Bir toplantı seçerek eşleştirme durumunu görüntüleyin.", "muted")
        layout.addWidget(self.matching_status)
        self.proposals_heading = label("Bekleyen öneriler", "sectionTitle")
        layout.addWidget(self.proposals_heading)
        self.proposals_scroll = QScrollArea()
        self.proposals_scroll.setWidgetResizable(True)
        self.proposals_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.proposals_host = QWidget()
        self.proposals_layout = QVBoxLayout(self.proposals_host)
        self.proposals_layout.setContentsMargins(2, 5, 8, 8)
        self.proposals_layout.setSpacing(7)
        self.proposals_scroll.setWidget(self.proposals_host)
        layout.addWidget(self.proposals_scroll, 1)

    def _connect_filters(self) -> None:
        for combo in (self.status_filter, self.owner_filter, self.due_filter, self.date_filter, self.meeting_filter):
            combo.currentIndexChanged.connect(self._render_actions)
        self.meeting_selector.currentIndexChanged.connect(self._render_matching)

    @staticmethod
    def _make_filter(hint: str, values: list[str]) -> QComboBox:
        combo = QComboBox()
        combo.setAccessibleName(hint)
        combo.setToolTip(hint)
        combo.addItems(values)
        combo.setMinimumWidth(90)
        return combo

    @staticmethod
    def _filter_field(hint: str, combo: QComboBox) -> QWidget:
        field = QWidget()
        layout = QVBoxLayout(field)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(2)
        layout.addWidget(label(hint, "muted"))
        layout.addWidget(combo)
        return field

    def _synthetic_visibility_changed(self, checked: bool) -> None:
        self.include_synthetic = bool(checked)
        self.syntheticVisibilityChanged.emit(self.include_synthetic)

    def set_proposal_busy(self, proposal_id: str, busy: bool) -> None:
        buttons = self._proposal_buttons.get(proposal_id)
        if buttons:
            for button in buttons:
                button.setEnabled(not busy)

    def set_proposal_decision_result(self, proposal_id: str, message: str) -> None:
        buttons = self._proposal_buttons.get(proposal_id)
        if buttons:
            for button in buttons:
                button.setEnabled(False)
        if message:
            self.matching_status.setText(message)

    def set_matching_message(self, message: str, meeting_id: str | None = None) -> None:
        if meeting_id is not None and str(self.meeting_selector.currentData()) != str(meeting_id):
            return
        self.matching_status.setText(message or "")

    def set_matching_enabled(self, enabled: bool) -> None:
        self.match_button.setEnabled(bool(enabled and self.meeting_selector.currentData()))

    def update_meetings(
        self,
        meetings: list[MeetingRecord],
        actions: list[dict[str, Any]],
        proposals: list[dict[str, Any]] | None = None,
        reconciliation_runs: list[dict[str, Any]] | None = None,
        *,
        select_meeting_id: str | None = None,
    ) -> None:
        selected_before = self.meeting_selector.currentData()
        self.meetings = list(meetings)
        self.actions = list(actions)
        if proposals is not None:
            self.proposals = list(proposals)
        if reconciliation_runs is not None:
            self.reconciliation_runs = list(reconciliation_runs)
        self._replace_combo(self.date_filter, ["Tümü", *sorted({
            meeting.meeting_date.isoformat()
            for meeting in self.meetings if meeting.meeting_date
        }, reverse=True)])
        self._replace_combo(self.meeting_filter, ["Tümü", *[meeting.title for meeting in self.meetings]])
        self._refresh_owner_filter()
        self._refresh_counters()
        self._refresh_meeting_selector(select_meeting_id or selected_before)
        self._render_actions()
        self._render_matching()
        if self._history_dialog and self._history_dialog.isVisible():
            self._populate_history_dialog()

    @staticmethod
    def _replace_combo(combo: QComboBox, values: list[str]) -> None:
        current = combo.currentText()
        combo.blockSignals(True)
        combo.clear()
        combo.addItems(values)
        index = combo.findText(current)
        combo.setCurrentIndex(max(0, index))
        combo.blockSignals(False)

    def _refresh_owner_filter(self) -> None:
        owners = {
            "Atanmamış" if action.get("owner") is None else display_value(action.get("owner"))
            for action in self.actions
        }
        self._replace_combo(self.owner_filter, ["Tümü", *sorted(owners)])

    def _refresh_meeting_selector(self, preferred_id: Any = None) -> None:
        options = [
            meeting for meeting in self.meetings
            if meeting.analysis_status in {"completed", "completed_partial"}
        ]
        options.sort(key=lambda item: (item.started_at or item.meeting_datetime or "", item.title), reverse=True)
        self.meeting_selector.blockSignals(True)
        self.meeting_selector.clear()
        for meeting in options:
            date_text = format_date(meeting.started_at or meeting.meeting_datetime, include_time=True)
            title = meeting.title + (f" · {date_text}" if date_text else "")
            self.meeting_selector.addItem(title, meeting.meeting_id)
        index = self.meeting_selector.findData(preferred_id) if preferred_id else -1
        self.meeting_selector.setCurrentIndex(index if index >= 0 else (0 if options else -1))
        self.meeting_selector.blockSignals(False)

    def _refresh_counters(self) -> None:
        totals = {key: 0 for key in self.counter_labels}
        for action in self.actions:
            status = self._normalize_status(action.get("status"))
            if action.get("requires_confirmation"):
                totals["pending"] += 1
            elif status in {"planlandı", "todo", "planned"}:
                totals["planned"] += 1
            elif status in {"devam ediyor", "in_progress"}:
                totals["ongoing"] += 1
            elif status in {"tamamlandı", "completed", "done", "closed"}:
                totals["completed"] += 1
        for key, value in totals.items():
            self.counter_labels[key].setText(str(value))

    @staticmethod
    def _normalize_status(value: Any) -> str:
        return str(value or "").strip().casefold()

    def _render_actions(self) -> None:
        self._clear_layout(self.items_layout)
        self._proposal_buttons.clear()
        meetings_by_id = {meeting.meeting_id: meeting for meeting in self.meetings}
        filtered: list[tuple[MeetingRecord, dict[str, Any]]] = []
        status_map = {
            "taslak": {"taslak", "draft"}, "yapılacak": {"planlandı", "planned", "todo"},
            "devam ediyor": {"devam ediyor", "in_progress"}, "engellendi": {"engellendi", "blocked"},
            "tamamlandı": {"tamamlandı", "completed", "done", "closed"},
            "iptal edildi": {"iptal edildi", "cancelled", "canceled"},
        }
        for action in self.actions:
            meeting = meetings_by_id.get(str(action.get("meeting_id", "")))
            if meeting is None:
                continue
            if self.due_filter.currentText() == "Termin var" and not action.get("due_date"):
                continue
            if self.due_filter.currentText() == "Termin yok" and action.get("due_date"):
                continue
            status = self._normalize_status(action.get("status"))
            selected_status = self.status_filter.currentText()
            if selected_status == "Onay bekleyen" and not action.get("requires_confirmation"):
                continue
            if selected_status in status_map and status not in status_map[selected_status]:
                continue
            owner = display_value(action.get("owner"))
            selected_owner = self.owner_filter.currentText()
            if selected_owner == "Atanmamış" and owner != "Belirtilmedi":
                continue
            if selected_owner not in {"Tümü", owner}:
                continue
            if self.date_filter.currentText() != "Tümü" and (
                meeting.meeting_date is None or meeting.meeting_date.isoformat() != self.date_filter.currentText()
            ):
                continue
            if self.meeting_filter.currentText() != "Tümü" and meeting.title != self.meeting_filter.currentText():
                continue
            filtered.append((meeting, action))

        filtered.sort(key=lambda pair: self._action_updated_key(pair[0], pair[1]), reverse=True)
        if not filtered:
            self.items_layout.addWidget(empty_state(
                "Aksiyon bulunamadı",
                "Filtreleri kontrol edin veya sentetik toplantıları görmek için ilgili seçeneği açın.",
            ))
            self.items_layout.addStretch(1)
            return
        for meeting, action in filtered:
            self._render_action_card(meeting, action)
        self.items_layout.addStretch(1)

    def _render_action_card(self, meeting: MeetingRecord, action: dict[str, Any]) -> None:
        action_card, action_layout = card(spacing=5)
        action_layout.setContentsMargins(12, 9, 12, 9)
        header = QHBoxLayout()
        title = label(str(action.get("action_title", "Aksiyon")), "sectionTitle")
        title.setToolTip(str(action.get("description") or ""))
        header.addWidget(title, 1)
        state = (
            "Onay bekliyor" if action.get("requires_confirmation")
            else self._status_label(action.get("status"))
        )
        header.addWidget(label(state, "muted"))
        action_layout.addLayout(header)

        updated_at, _created_at = self._action_timestamps(meeting, action)
        meeting_date = meeting.meeting_date.strftime("%d.%m.%Y") if meeting.meeting_date else "Tarih belirtilmedi"
        meta = (
            f"Sorumlu: {display_value(action.get('owner'))}  ·  "
            f"Termin: {self._due_date_label(action.get('due_date'))}  ·  "
            f"Toplantı: {meeting.title} ({meeting_date})  ·  "
            f"Güncellendi: {format_date(updated_at, include_time=True) if updated_at else 'Belirtilmedi'}"
        )
        action_layout.addWidget(label(meta, "muted"))

        buttons = QHBoxLayout()
        details_toggle = QToolButton()
        details_toggle.setText("Kanıt ve geçmiş")
        details_toggle.setCheckable(True)
        details_panel = QWidget()
        details_layout = QVBoxLayout(details_panel)
        details_layout.setContentsMargins(4, 3, 4, 3)
        details_layout.setSpacing(3)
        details_panel.hide()
        details_toggle.toggled.connect(details_panel.setVisible)
        if action.get("description"):
            details_layout.addWidget(label(str(action["description"]), "muted"))
        if action.get("original_due_date_expression"):
            details_layout.addWidget(label(f"İlk termin ifadesi: {action['original_due_date_expression']}", "muted"))
        if action.get("evidence_quote"):
            details_layout.addWidget(label(f"Kanıt: “{action['evidence_quote']}”", "muted"))
        if action.get("status_history"):
            history_text = "\n".join(
                f"{format_date(change.get('changed_at'), include_time=True)} · "
                f"{self._status_label(change.get('old_status'))} → {self._status_label(change.get('new_status'))}"
                for change in action["status_history"][:5]
            )
            details_layout.addWidget(label(f"Durum geçmişi\n{history_text}", "muted"))
        if action.get("related_meetings"):
            for relation in action["related_meetings"][:3]:
                rel_title = str(relation.get("meeting_title") or "Toplantı")
                rel_date = format_date(relation.get("meeting_started_at"))
                details_layout.addWidget(label(
                    f"İlişki: {rel_title} · {rel_date} · {self._relation_label(relation.get('relation_type'))}",
                    "muted",
                ))
                if relation.get("evidence_quote"):
                    details_layout.addWidget(label(f"Kanıt: “{relation['evidence_quote']}”", "muted"))
        buttons.addWidget(details_toggle)
        buttons.addStretch(1)
        open_button = QPushButton("Toplantıyı aç")
        meeting_id = meeting.meeting_id
        open_button.clicked.connect(lambda _checked=False, key=meeting_id: self.openMeetingRequested.emit(key))
        buttons.addWidget(open_button)
        if action.get("requires_confirmation") and self._normalize_status(action.get("status")) in {"taslak", "draft"}:
            approve_draft = QPushButton("Yapılacak olarak onayla")
            action_id = str(action.get("action_id", ""))
            approve_draft.clicked.connect(
                lambda _checked=False, key=action_id: self.newActionApprovalRequested.emit(key)
            )
            buttons.addWidget(approve_draft)
        action_layout.addLayout(buttons)
        action_layout.addWidget(details_panel)
        self.items_layout.addWidget(action_card)

    def _render_matching(self) -> None:
        self._clear_layout(self.proposals_layout)
        self._proposal_buttons.clear()
        meeting_id = self.meeting_selector.currentData()
        if not meeting_id:
            self.matching_status.setText("Eşleştirme için analizi tamamlanmış bir toplantı yok.")
            self.match_button.setEnabled(False)
            self.proposals_layout.addWidget(empty_state("Toplantı bulunamadı", "Önce analiz edilmiş bir toplantı seçin."))
            return
        run = next((item for item in self.reconciliation_runs if str(item.get("meeting_id")) == str(meeting_id)), None)
        self.match_button.setEnabled(not (run and run.get("status") == "running"))
        self.match_button.setText("Yeniden eşleştir" if run else "Aksiyonları eşleştir")
        if run is None:
            self.matching_status.setText("Bu toplantı için henüz eşleştirme çalıştırılmadı.")
        elif run.get("status") == "running":
            self.matching_status.setText("Aksiyon eşleştirmesi devam ediyor…")
        elif run.get("status") == "failed":
            self.matching_status.setText(f"Eşleştirme başarısız: {self._error_label(run.get('error_code'))}.")
        elif int(run.get("candidate_count", 0) or 0) == 0:
            self.matching_status.setText("Eşleştirme tamamlandı; karşılaştırılacak geçmiş aksiyon bulunamadı.")
        elif int(run.get("proposal_count", 0) or 0) == 0:
            self.matching_status.setText(
                f"Eşleştirme tamamlandı · {run.get('candidate_count', 0)} aday · öneri yok."
            )
        else:
            self.matching_status.setText(
                f"Eşleştirme tamamlandı · {run.get('candidate_count', 0)} aday · "
                f"{run.get('proposal_count', 0)} bekleyen öneri."
            )

        pending = [
            proposal for proposal in self.proposals
            if proposal.get("status") == "pending" and str(proposal.get("meeting_id")) == str(meeting_id)
        ]
        self.proposals_heading.setText(f"Bekleyen öneriler · {len(pending)}")
        if not pending:
            self.proposals_layout.addWidget(empty_state(
                "Bekleyen öneri yok",
                "Başarılı bir sıfır önerili çalışma, başarısız çalışmadan ayrı olarak yukarıda gösterilir.",
            ))
            self.proposals_layout.addStretch(1)
            return
        for proposal in pending:
            self._render_proposal(proposal)
        self.proposals_layout.addStretch(1)

    def _request_reconciliation(self) -> None:
        meeting_id = self.meeting_selector.currentData()
        if not meeting_id:
            return
        already_run = any(str(run.get("meeting_id")) == str(meeting_id) for run in self.reconciliation_runs)
        self.match_button.setEnabled(False)
        self.matching_status.setText("Aksiyonlar karşılaştırılıyor…")
        self.retryReconciliationRequested.emit(str(meeting_id), already_run)

    def _render_proposal(self, proposal: dict[str, Any]) -> None:
        proposal_card, layout = card(spacing=5)
        layout.setContentsMargins(12, 9, 12, 9)
        layout.addWidget(label(
            f"{self._proposal_kind_label(proposal.get('proposal_kind'))} · "
            f"{proposal.get('action_title') or 'Mevcut aksiyon'}",
            "sectionTitle",
        ))
        layout.addWidget(label(
            f"Kaynak toplantı: {proposal.get('action_source_meeting_title') or 'Belirtilmedi'} · "
            f"Yeni toplantı: {proposal.get('meeting_title') or 'Belirtilmedi'}",
            "muted",
        ))
        changes = []
        if proposal.get("changes_status"):
            changes.append(
                f"Durum: {self._status_label(proposal.get('current_status'))} → "
                f"{self._status_label(proposal.get('proposed_status'))}"
            )
        if proposal.get("changes_owner"):
            changes.append(
                f"Sorumlu: {display_value(proposal.get('current_owner'))} → "
                f"{display_value(proposal.get('proposed_owner'))}"
            )
        if proposal.get("changes_due_date"):
            changes.append(
                f"Termin: {self._due_date_label(proposal.get('current_due_date'))} → "
                f"{self._due_date_label(proposal.get('proposed_due_date'))}"
            )
        layout.addWidget(label("   ·   ".join(changes) or "İlişki önerisi; aksiyon durumu değişmiyor.", "muted"))
        if (
            proposal.get("current_status") != proposal.get("expected_status")
            or proposal.get("current_owner") != proposal.get("expected_owner")
            or proposal.get("current_due_date") != proposal.get("expected_due_date")
        ):
            layout.addWidget(label(
                "Aksiyon öneri oluşturulduktan sonra değişmiş; onay sırasında öneri geçersizleşebilir.",
                "muted",
            ))
        if proposal.get("related_action_title"):
            layout.addWidget(label(f"Yeni toplantıdaki aksiyon: {proposal['related_action_title']}", "muted"))
        if proposal.get("evidence_quote"):
            layout.addWidget(label(f"Kanıt: “{proposal['evidence_quote']}”", "muted"))
        if proposal.get("rationale"):
            layout.addWidget(label(f"Gerekçe: {proposal['rationale']}", "muted"))

        footer = QHBoxLayout()
        source_id = str(proposal.get("action_source_meeting_id") or "")
        target_id = str(proposal.get("meeting_id") or "")
        if source_id:
            source = QPushButton("Kaynak toplantıyı aç")
            source.clicked.connect(lambda _checked=False, key=source_id: self.openMeetingRequested.emit(key))
            footer.addWidget(source)
        if target_id:
            target = QPushButton("Yeni toplantıyı aç")
            target.clicked.connect(lambda _checked=False, key=target_id: self.openMeetingRequested.emit(key))
            footer.addWidget(target)
        footer.addStretch(1)
        approve = QPushButton("Onayla")
        approve.setObjectName("primaryButton")
        reject = QPushButton("Reddet")
        proposal_id = str(proposal.get("proposal_id", ""))
        approve.clicked.connect(lambda _checked=False, key=proposal_id: self.proposalDecisionRequested.emit(key, True))
        reject.clicked.connect(lambda _checked=False, key=proposal_id: self.proposalDecisionRequested.emit(key, False))
        self._proposal_buttons[proposal_id] = (approve, reject)
        footer.addWidget(approve)
        footer.addWidget(reject)
        layout.addLayout(footer)
        self.proposals_layout.addWidget(proposal_card)

    def _show_history_dialog(self) -> None:
        if self._history_dialog is None:
            self._history_dialog = QDialog(self)
            self._history_dialog.setWindowTitle("Aksiyon Eşleştirme İşlem Geçmişi")
            self._history_dialog.resize(720, 520)
            dialog_layout = QVBoxLayout(self._history_dialog)
            self.history_scroll = QScrollArea()
            self.history_scroll.setWidgetResizable(True)
            self.history_host = QWidget()
            self.history_layout = QVBoxLayout(self.history_host)
            self.history_scroll.setWidget(self.history_host)
            dialog_layout.addWidget(self.history_scroll)
            close = QPushButton("Kapat")
            close.clicked.connect(self._history_dialog.close)
            dialog_layout.addWidget(close)
        self._populate_history_dialog()
        self._history_dialog.show()
        self._history_dialog.raise_()
        self._history_dialog.activateWindow()

    def _populate_history_dialog(self) -> None:
        self._clear_layout(self.history_layout)
        if not self.reconciliation_runs:
            self.history_layout.addWidget(empty_state("İşlem geçmişi boş", "Henüz eşleştirme çalışması yok."))
            return
        for run in self.reconciliation_runs:
            self._render_reconciliation_run(run, self.history_layout)
        self.history_layout.addStretch(1)

    def _render_reconciliation_run(self, run: dict[str, Any], layout: QVBoxLayout) -> None:
        status = run.get("status")
        title = str(run.get("meeting_title") or "Toplantı")
        started = format_date(run.get("started_at"), include_time=True)
        if status == "running":
            message = f"{title} · {started}: Eşleştirme devam ediyor."
        elif status == "completed":
            message = (
                f"{title} · {started}: Tamamlandı · {run.get('candidate_count', 0)} aday · "
                f"{run.get('proposal_count', 0)} öneri"
            )
        else:
            message = f"{title} · {started}: Başarısız · {self._error_label(run.get('error_code'))}"
        run_card, run_layout = card(spacing=3)
        run_layout.addWidget(label(message, "muted"))
        layout.addWidget(run_card)

    def _action_updated_key(self, meeting: MeetingRecord, action: dict[str, Any]) -> tuple[float, float]:
        updated, created = self._action_timestamps(meeting, action)
        return self._timestamp_sort_value(updated), self._timestamp_sort_value(created)

    @staticmethod
    def _timestamp_sort_value(value: str) -> float:
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            return parsed.timestamp()
        except (TypeError, ValueError, OverflowError):
            return 0.0

    @staticmethod
    def _action_timestamps(meeting: MeetingRecord, action: dict[str, Any]) -> tuple[str, str]:
        history = action.get("status_history") or []
        created = str(action.get("action_created_at") or action.get("created_at") or "")
        links = action.get("related_meetings") or []
        candidates = [
            str(value) for value in (
                history[-1].get("changed_at") if history else None,
                links[-1].get("created_at") if links else None,
                action.get("updated_at"), action.get("action_created_at"), action.get("created_at"),
            ) if value
        ]
        return max(candidates, key=ActionCenterPage._timestamp_sort_value, default=created), created

    @staticmethod
    def _due_date_label(value: Any) -> str:
        return format_date(value) if value else "Belirtilmedi"

    @staticmethod
    def _status_label(value: Any) -> str:
        return {
            "taslak": "Taslak", "planlandı": "Yapılacak", "devam ediyor": "Devam ediyor",
            "engellendi": "Engellendi", "tamamlandı": "Tamamlandı", "iptal edildi": "İptal edildi",
            "draft": "Taslak", "todo": "Yapılacak", "planned": "Yapılacak",
            "in_progress": "Devam ediyor", "blocked": "Engellendi", "completed": "Tamamlandı",
            "cancelled": "İptal edildi", "canceled": "İptal edildi",
        }.get(str(value or "").casefold(), display_value(value))

    @staticmethod
    def _proposal_kind_label(value: Any) -> str:
        return {
            "repeated": "Tekrarlanan aksiyon", "progress": "İlerleme", "completed": "Tamamlanma",
            "new_blocker": "Yeni engel", "blocker_resolved": "Engel çözüldü",
            "due_date_changed": "Termin değişikliği", "owner_changed": "Sorumlu değişikliği",
        }.get(str(value), "Aksiyon eşleştirmesi")

    @classmethod
    def _relation_label(cls, value: Any) -> str:
        return cls._proposal_kind_label(value)

    @staticmethod
    def _error_label(value: Any) -> str:
        known = {
            "quota": "Gemini kota sınırı", "timeout": "zaman aşımı", "connection": "bağlantı sorunu",
            "invalid_output": "yanıt doğrulanamadı", "database": "yerel kayıt hatası",
            "api_error": "Gemini API yanıt hatası", "authorization": "Gemini API yetkilendirme hatası",
            "agent_error": "eşleştirme işlemi hatası", "server_unavailable": "Gemini geçici olarak yanıt vermedi",
        }
        text = str(value or "")
        if text in known:
            return known[text]
        if text.startswith("api_http_") and text[9:].isdigit():
            return "Gemini geçici olarak yanıt vermedi" if text[9:] in {"500", "502", "503", "504"} else "Gemini API yanıt hatası"
        return "beklenmeyen eşleştirme hatası"

    @classmethod
    def _clear_layout(cls, layout: Any) -> None:
        while layout.count():
            item = layout.takeAt(0)
            child_layout = item.layout()
            if child_layout is not None:
                cls._clear_layout(child_layout)
                child_layout.deleteLater()
                continue
            widget = item.widget()
            if widget is not None:
                widget.hide()
                widget.setParent(None)
                widget.deleteLater()


__all__ = ["ActionCenterPage"]
