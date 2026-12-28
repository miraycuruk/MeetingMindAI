"""Onay, toplantı bilgisi ve WASAPI cihaz seçimi."""

from __future__ import annotations

from typing import Any

from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QLabel,
    QLineEdit,
    QVBoxLayout,
)


class NewMeetingDialog(QDialog):
    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Yeni toplantı")
        self.setMinimumWidth(560)
        self._devices_ready = False

        layout = QVBoxLayout(self)
        form = QFormLayout()
        self.title_input = QLineEdit()
        self.title_input.setPlaceholderText("Örn. Haftalık ekip toplantısı")
        form.addRow("Toplantı adı", self.title_input)

        self.type_combo = QComboBox()
        self.type_combo.addItems([
            "Genel", "Günlük toplantı", "Teknik toplantı", "Proje değerlendirmesi",
            "Müşteri toplantısı", "Planlama",
        ])
        form.addRow("Toplantı türü", self.type_combo)

        self.synthetic_test = QCheckBox("Bu toplantı sentetik test verisidir")
        self.synthetic_test.setToolTip(
            "Seçildiğinde toplantı geçmişinde test verisi olarak işaretlenir; mevcut kayıtlar değişmez."
        )
        form.addRow("Test", self.synthetic_test)

        self.microphone_combo = QComboBox()
        self.microphone_combo.addItem("WASAPI mikrofonları yükleniyor…")
        self.microphone_combo.setEnabled(False)
        form.addRow("Mikrofon", self.microphone_combo)

        self.output_combo = QComboBox()
        self.output_combo.addItem("WASAPI çıkışları yükleniyor…")
        self.output_combo.setEnabled(False)
        form.addRow("Sistem sesi çıkışı", self.output_combo)
        layout.addLayout(form)

        self.device_note = QLabel("Ses aygıtları ayrı bir worker thread üzerinde aranıyor…")
        self.device_note.setWordWrap(True)
        self.device_note.setObjectName("muted")
        layout.addWidget(self.device_note)

        privacy = QLabel(
            "GİZLİLİK VE AKTARIM: Onay verdiğinizde seçilen mikrofon ve sistem çıkışı "
            "canlı olarak yakalanır. Seçili sistem çıkışında çalan toplantı, uygulama ve "
            "bildirim sesleri dahil tüm sesler Google Gemini Live API'ye gönderilebilir. "
            "Toplantı durdurulunca nihai transkript ayrıca Google Gemini analiz servisine "
            "gönderilir. Ham ses dosyası varsayılan olarak saklanmaz; nihai transkript ve "
            "analiz yerel JSON dosyasında tutulur."
        )
        privacy.setWordWrap(True)
        privacy.setStyleSheet(
            "QLabel { background:#fff8e8; color:#664d18; border:1px solid #f0dca8; "
            "border-radius:8px; padding:11px; }"
        )
        layout.addWidget(privacy)

        self.consent = QCheckBox(
            "Mikrofon ve seçili sistem sesinin yakalanıp Google Gemini'ye aktarılmasını onaylıyorum."
        )
        self.consent.stateChanged.connect(self._update_start_enabled)
        layout.addWidget(self.consent)

        self.error_note = QLabel()
        self.error_note.setWordWrap(True)
        self.error_note.setStyleSheet("color:#a32727;")
        layout.addWidget(self.error_note)

        self.buttons = QDialogButtonBox()
        self.start_button = self.buttons.addButton("Toplantıyı başlat", QDialogButtonBox.ButtonRole.AcceptRole)
        self.close_button = self.buttons.addButton(QDialogButtonBox.StandardButton.Cancel)
        self.close_button.setText("İptal")
        self.start_button.setObjectName("primaryButton")
        self.start_button.setEnabled(False)
        self.start_button.clicked.connect(self.accept)
        self.close_button.clicked.connect(self.reject)
        layout.addWidget(self.buttons)

        self.title_input.textChanged.connect(self._update_start_enabled)
        self.microphone_combo.currentIndexChanged.connect(self._update_start_enabled)
        self.output_combo.currentIndexChanged.connect(self._update_start_enabled)

    def populate_devices(self, devices: dict[str, Any]) -> None:
        microphones = devices.get("microphones", [])
        outputs = devices.get("outputs", [])
        self.microphone_combo.clear()
        self.output_combo.clear()
        for item in microphones:
            default = " · Varsayılan" if item.get("is_default") else ""
            title = (
                f"{item['name']} · {item['sample_rate']} Hz · "
                f"{item['channels']} kanal{default}"
            )
            self.microphone_combo.addItem(title, item)
            if item.get("is_default"):
                self.microphone_combo.setCurrentIndex(self.microphone_combo.count() - 1)
        for item in outputs:
            default = " · Varsayılan" if item.get("is_default") else ""
            title = (
                f"{item['name']} · loopback: {item['loopback_name']} · "
                f"{item['loopback_sample_rate']} Hz · {item['loopback_channels']} kanal{default}"
            )
            self.output_combo.addItem(title, item)
            if item.get("is_default"):
                self.output_combo.setCurrentIndex(self.output_combo.count() - 1)
        self._devices_ready = bool(microphones and outputs)
        self.microphone_combo.setEnabled(self._devices_ready)
        self.output_combo.setEnabled(self._devices_ready)
        if self._devices_ready:
            self.device_note.setText(
                "Seçilen aygıtların desteklediği giriş formatı bağlantı öncesinde yeniden doğrulanır."
            )
        else:
            self.device_note.setText("Kullanılabilir WASAPI mikrofonu veya loopback çıkışı bulunamadı.")
        self._update_start_enabled()

    def show_device_error(self, message: str) -> None:
        self._devices_ready = False
        self.microphone_combo.setEnabled(False)
        self.output_combo.setEnabled(False)
        self.device_note.setText("Ses aygıtları listelenemedi.")
        self.error_note.setText(message)
        self._update_start_enabled()

    def meeting_configuration(self) -> dict[str, Any]:
        microphone = self.microphone_combo.currentData()
        output = self.output_combo.currentData()
        if not isinstance(microphone, dict) or not isinstance(output, dict):
            raise ValueError("Mikrofon ve sistem sesi aygıtlarını seçin.")
        return {
            "title": self.title_input.text().strip(),
            "meeting_type": self.type_combo.currentText(),
            "consent_confirmed": self.consent.isChecked(),
            "microphone_index": int(microphone["index"]),
            "output_index": int(output["index"]),
            "microphone_name": str(microphone["name"]),
            "output_name": str(output["name"]),
            "is_synthetic": self.synthetic_test.isChecked(),
        }

    def _update_start_enabled(self, *_args: Any) -> None:
        self.start_button.setEnabled(
            self._devices_ready
            and bool(self.title_input.text().strip())
            and self.consent.isChecked()
            and self.microphone_combo.currentData() is not None
            and self.output_combo.currentData() is not None
        )

