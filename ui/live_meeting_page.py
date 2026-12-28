"""Canlı kayıt durumu, ara/final transkript ve toplantı analizi görünümü."""

from __future__ import annotations

import time
from typing import Any

from PySide6.QtCore import QTimer, Qt, Signal
from PySide6.QtWidgets import (
    QHBoxLayout,
    QListWidget,
    QPushButton,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from ui.common import as_list, card, display_value, label


def _source_name(source: str) -> str:
    return "Ben" if source == "MIC" else "Sistem sesi" if source == "SYSTEM" else source


def _time_text(seconds: float) -> str:
    total = max(0, int(seconds))
    hours, remainder = divmod(total, 3600)
    minutes, seconds = divmod(remainder, 60)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d}" if hours else f"{minutes:02d}:{seconds:02d}"


def _status_text(value: str) -> str:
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


class LiveMeetingPage(QWidget):
    stopRequested = Signal()
    openMeetingRequested = Signal(str)

    def __init__(self) -> None:
        super().__init__()
        self.meeting_id: str | None = None
        self._monotonic_origin: float | None = None
        self._finished = False

        outer = QVBoxLayout(self)
        outer.setContentsMargins(24, 18, 24, 22)
        outer.setSpacing(12)

        header = QHBoxLayout()
        heading_box = QVBoxLayout()
        heading_box.addWidget(label("Canlı toplantı", "pageTitle"))
        self.title_label = label("Toplantı hazırlanıyor…", "muted")
        heading_box.addWidget(self.title_label)
        header.addLayout(heading_box, 1)
        self.elapsed_label = label("00:00", "pageTitle")
        header.addWidget(self.elapsed_label)
        self.stop_button = QPushButton("Toplantıyı durdur")
        self.stop_button.setObjectName("primaryButton")
        self.stop_button.clicked.connect(self._request_stop)
        header.addWidget(self.stop_button)
        outer.addLayout(header)

        self.status_label = label("Gemini Live bağlantıları hazırlanıyor…", "sectionTitle")
        outer.addWidget(self.status_label)
        self.device_label = label("MIC: seçilen mikrofon   ·   SYSTEM: seçilen WASAPI loopback", "muted")
        outer.addWidget(self.device_label)

        self.timer = QTimer(self)
        self.timer.setInterval(250)
        self.timer.timeout.connect(self._update_elapsed)

        self.interim_cards: dict[str, tuple[Any, Any]] = {}
        interim_row = QHBoxLayout()
        for source in ("MIC", "SYSTEM"):
            panel, panel_layout = card(spacing=8)
            panel_layout.addWidget(label(f"{_source_name(source)} · ara transkripsiyon", "sectionTitle"))
            text_label = label("Konuşma bekleniyor…", "muted")
            panel_layout.addWidget(text_label)
            interim_row.addWidget(panel, 1)
            self.interim_cards[source] = (panel, text_label)
        outer.addLayout(interim_row)

        transcript, transcript_layout = card(spacing=8)
        transcript_layout.addWidget(label("Nihai transkripsiyon", "sectionTitle"))
        transcript_layout.addWidget(label(
            "Zaman damgaları API yanıtının alındığı zamanı gösterir; konuşmanın kesin başlangıcı değildir.",
            "muted",
        ))
        self.final_list = QListWidget()
        self.final_list.setWordWrap(True)
        self.final_list.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        transcript_layout.addWidget(self.final_list, 1)
        outer.addWidget(transcript, 2)

        self.analysis_scroll = QScrollArea()
        self.analysis_scroll.setWidgetResizable(True)
        self.analysis_content = QWidget()
        self.analysis_layout = QVBoxLayout(self.analysis_content)
        self.analysis_layout.setContentsMargins(0, 4, 8, 10)
        self.analysis_layout.setSpacing(10)
        self.analysis_scroll.setWidget(self.analysis_content)
        self.analysis_scroll.hide()
        outer.addWidget(self.analysis_scroll, 2)

        self.open_history_button = QPushButton("Toplantı geçmişinde aç")
        self.open_history_button.hide()
        self.open_history_button.clicked.connect(self._open_history)
        outer.addWidget(self.open_history_button)

    def begin(self, meeting_id: str, title: str, microphone: str, output: str) -> None:
        self.meeting_id = meeting_id
        self._monotonic_origin = None
        self._finished = False
        self.title_label.setText(title)
        self.status_label.setText("Bağlanıyor…")
        self.device_label.setText(f"MIC: {microphone}   ·   SYSTEM loopback: {output}")
        self.elapsed_label.setText("00:00")
        self.final_list.clear()
        self.analysis_scroll.hide()
        self.open_history_button.hide()
        self.stop_button.show()
        self.stop_button.setEnabled(True)
        for _panel, text_label in self.interim_cards.values():
            text_label.setText("Konuşma bekleniyor…")
        self.timer.stop()

    def set_status(self, text: str) -> None:
        self.status_label.setText(text)
        if "duraklat" in text.casefold() or "sonlandır" in text.casefold():
            self.stop_button.setEnabled(False)

    def meeting_started(self, event: dict[str, Any]) -> None:
        self._monotonic_origin = float(event.get("monotonic_origin", time.perf_counter()))
        devices = event.get("devices", {})
        formats = event.get("formats", {})
        mic_format = formats.get("MIC", {})
        system_format = formats.get("SYSTEM", {})
        self.device_label.setText(
            f"MIC: {devices.get('MIC', 'seçilen mikrofon')} "
            f"({mic_format.get('sample_rate', '?')} Hz/{mic_format.get('channels', '?')} kanal)   ·   "
            f"SYSTEM loopback: {devices.get('SYSTEM', 'seçilen çıkış')} "
            f"({system_format.get('sample_rate', '?')} Hz/{system_format.get('channels', '?')} kanal)   ·   "
            "Gemini'ye gönderim: 16 kHz mono PCM16"
        )
        self.status_label.setText("● Kayıt devam ediyor — mikrofon ve sistem sesi aktarılıyor")
        self.timer.start()
        self._update_elapsed()

    def capture_stopped(self, duration_seconds: float) -> None:
        """Süreyi, ses stream'leri gerçekten kapandıktan sonra sabitler."""
        self.timer.stop()
        self.elapsed_label.setText(_time_text(duration_seconds))
        self.status_label.setText("Ses yakalama tamamlandı; kalan sesler ve transkriptler işleniyor…")

    def update_interim(self, source: str, timestamp_seconds: float, text: str) -> None:
        entry = self.interim_cards.get(source)
        if entry is None:
            return
        entry[1].setText(f"[{_time_text(timestamp_seconds)} · API yanıt zamanı] {text}")

    def add_final(self, segment: dict[str, Any]) -> None:
        source = str(segment.get("source", ""))
        timestamp = float(segment.get("timestamp_seconds", 0.0))
        text = str(segment.get("text", ""))
        if source in self.interim_cards:
            self.interim_cards[source][1].setText("Son final parça alındı.")
        self.final_list.addItem(f"[{_time_text(timestamp)} · API yanıtı]  {_source_name(source)}: {text}")
        self.final_list.scrollToBottom()

    def show_result(self, result: dict[str, Any]) -> None:
        self._finished = True
        self.timer.stop()
        self.stop_button.setEnabled(False)
        duration = result.get("duration_seconds")
        if isinstance(duration, (int, float)):
            self.elapsed_label.setText(_time_text(float(duration)))

        session_status = str(result.get("session_status", "unknown"))
        analysis_status = str(result.get("analysis_status", "not_run"))
        session_error = result.get("session_error")
        analysis_error = result.get("analysis_error")
        if session_status == "completed":
            session_label = "Ses akışı ve transkripsiyon tamamlandı"
        elif session_status == "completed_no_transcript":
            session_label = "Ses akışı tamamlandı; nihai transkript alınmadı"
        elif session_status == "completed_incomplete_transcript":
            session_label = "Ses akışı tamamlandı; transkript kısmi olabilir"
        else:
            session_label = f"Ses akışı eksik veya başarısız ({_status_text(session_status)})"
        if analysis_status == "completed":
            analysis_label = "Analiz tamamlandı"
        elif analysis_status == "completed_partial":
            analysis_label = "Analiz tamamlandı; girdi kısmi transkript içeriyor"
        elif analysis_status == "failed":
            analysis_label = "Analiz: Başarısız"
        elif analysis_status == "running":
            analysis_label = "Analiz ediliyor"
        else:
            analysis_label = f"Analiz: {_status_text(analysis_status)}"
        details = [session_label, analysis_label]
        if session_error:
            details.append(str(session_error))
        if analysis_error:
            details.append(str(analysis_error))
        if result.get("storage_error"):
            details.append(f"Yerel kayıt uyarısı: {result['storage_error']}")
        self.status_label.setText(" · ".join(details))

        analysis = result.get("analysis")
        if analysis_status in {"completed", "completed_partial"} and isinstance(analysis, dict):
            self._render_analysis(analysis, result.get("metrics", {}))
            self.analysis_scroll.show()
        elif result.get("metrics"):
            self._render_metrics(result.get("metrics", {}))
            self.analysis_scroll.show()
        self.open_history_button.show()

    def _render_analysis(self, analysis: dict[str, Any], metrics: dict[str, Any]) -> None:
        self._clear_analysis()
        summary, summary_layout = card()
        summary_layout.addWidget(label("Toplantı özeti", "sectionTitle"))
        summary_layout.addWidget(label(str(analysis.get("executive_summary") or "Özet yok.")))
        self.analysis_layout.addWidget(summary)

        actions = as_list(analysis.get("action_items"))
        completed = [item for item in actions if str(item.get("status", "")).casefold() in {"completed", "tamamlandı"}]
        drafts = [item for item in actions if item not in completed and (item.get("requires_confirmation") or str(item.get("status", "")).casefold() in {"draft", "taslak"})]
        planned = [item for item in actions if item not in drafts and item not in completed]
        self._add_analysis_group("Onay bekleyen taslaklar", drafts, "action_title")
        self._add_analysis_group("Planlanan / onaylanmış aksiyonlar", planned, "action_title")
        self._add_analysis_group("Tamamlanan aksiyonlar", completed, "action_title")
        self._add_analysis_group("Öne çıkan konular", as_list(analysis.get("key_topics")), "title")
        self._add_analysis_group("Kararlar", as_list(analysis.get("decisions")), "title")
        self._add_analysis_group("Tamamlanan işler", as_list(analysis.get("completed_work")), "title")
        self._add_analysis_group("Riskler", as_list(analysis.get("risks")), "title")
        self._add_analysis_group("Engeller", as_list(analysis.get("blockers")), "title")
        self._add_analysis_group("Açık sorular", as_list(analysis.get("open_questions")), "title")
        self._add_analysis_group("Transkripsiyon uyarıları", as_list(analysis.get("transcription_warnings")), "title")
        self._render_metrics(metrics)

    def _render_metrics(self, metrics: dict[str, Any]) -> None:
        panel, panel_layout = card()
        panel_layout.addWidget(label("Toplantı ve ses metrikleri", "sectionTitle"))
        for source, source_title in (("MIC", "Ben"), ("SYSTEM", "Sistem sesi")):
            values = metrics.get(source)
            if not isinstance(values, dict) or not values.get("measurable"):
                panel_layout.addWidget(label(f"{source_title}: ölçülemedi", "muted"))
                continue
            panel_layout.addWidget(label(
                f"{source_title}: yakalanan {values.get('captured_duration_seconds', 0):.1f} sn · "
                f"gönderilen {values.get('sent_duration_seconds', 0):.1f} sn · "
                f"kayıp chunk {values.get('input_dropped_chunks', 0) + values.get('output_dropped_chunks', 0)} · "
                f"PortAudio overflow {values.get('portaudio_overflow_events', 0)}",
                "muted",
            ))
        self.analysis_layout.addWidget(panel)

    def _add_analysis_group(self, title: str, entries: list[dict[str, Any]], title_key: str) -> None:
        panel, panel_layout = card()
        panel_layout.addWidget(label(title, "sectionTitle"))
        if not entries:
            panel_layout.addWidget(label("Kayıt yok.", "muted"))
        for entry in entries:
            panel_layout.addWidget(label(str(entry.get(title_key, title)), "sectionTitle"))
            if entry.get("description"):
                panel_layout.addWidget(label(str(entry["description"])))
            if title_key == "action_title":
                state = (
                    "Taslak · kullanıcı onayı gerekli" if entry.get("requires_confirmation")
                    else _status_text(str(entry.get("status") or "planlandı"))
                )
                panel_layout.addWidget(label(
                    f"Sorumlu: {display_value(entry.get('owner'))} · "
                    f"Termin: {display_value(entry.get('due_date'))} · "
                    f"Durum: {state}",
                    "muted",
                ))
        self.analysis_layout.addWidget(panel)

    def _clear_analysis(self) -> None:
        while self.analysis_layout.count():
            item = self.analysis_layout.takeAt(0)
            if item.widget():
                item.widget().deleteLater()

    def _update_elapsed(self) -> None:
        if self._monotonic_origin is not None and not self._finished:
            self.elapsed_label.setText(_time_text(time.perf_counter() - self._monotonic_origin))

    def _request_stop(self) -> None:
        if self.stop_button.isEnabled():
            self.stop_button.setEnabled(False)
            self.status_label.setText("Durduruluyor… Ses kuyrukları güvenli biçimde işleniyor.")
            self.stopRequested.emit()

    def _open_history(self) -> None:
        if self.meeting_id:
            self.openMeetingRequested.emit(self.meeting_id)

