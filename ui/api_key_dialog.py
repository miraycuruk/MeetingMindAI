"""İlk kullanımda Gemini anahtarını güvenli şekilde almak için kısa ekran."""

from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QDialog, QHBoxLayout, QLabel, QLineEdit, QMessageBox, QPushButton, QVBoxLayout,
)

from security.gemini_credentials import CredentialManagerStore, GeminiCredentialError


class FirstRunApiKeyDialog(QDialog):
    def __init__(self, store: CredentialManagerStore, parent=None) -> None:
        super().__init__(parent)
        self.store = store
        self.setWindowTitle("MeetingMindAI'a hoş geldiniz")
        self.setMinimumWidth(540)
        layout = QVBoxLayout(self)
        heading = QLabel("MeetingMindAI'a hoş geldiniz.")
        heading.setStyleSheet("font-size: 20px; font-weight: 600;")
        layout.addWidget(heading)
        layout.addWidget(QLabel(
            "Gemini API anahtarı, toplantı transkripsiyonu ve AI analizleri için Google'ın "
            "Gemini hizmetine erişim sağlar. Yetkili kişisel anahtarınızı Google AI Studio'dan edinebilirsiniz."
        ))
        link = QLabel('<a href="https://aistudio.google.com/app/apikey">Google AI Studio · API anahtarı</a>')
        link.setOpenExternalLinks(True)
        layout.addWidget(link)
        layout.addWidget(QLabel(
            "Toplantı sesi transkripsiyon için, gerekli transkript ve rapor bilgileri de AI işlemleri için "
            "harici Google AI hizmetine gönderilir. Kurumsal kullanımda kurumunuzdan izin alın ve "
            "toplantı katılımcılarını bilgilendirin. API anahtarının kaydedilmesi API erişiminin "
            "doğrulandığı anlamına gelmez."
        ))
        self.key_input = QLineEdit()
        self.key_input.setEchoMode(QLineEdit.EchoMode.Password)
        self.key_input.setPlaceholderText("Gemini API anahtarı")
        self.key_input.setAccessibleName("Maskeli Gemini API anahtarı")
        layout.addWidget(self.key_input)
        row = QHBoxLayout()
        self.save_button = QPushButton("Kaydet ve devam et")
        self.save_button.setObjectName("primaryButton")
        self.local_button = QPushButton("Şimdilik yerel kullanıma geç")
        row.addWidget(self.save_button)
        row.addWidget(self.local_button)
        layout.addLayout(row)
        self.save_button.clicked.connect(self._save)
        self.local_button.clicked.connect(self.reject)

    def _save(self) -> None:
        value = self.key_input.text()
        try:
            self.store.save_key(value)
        except GeminiCredentialError as exc:
            QMessageBox.warning(self, "Anahtar kaydedilemedi", str(exc))
            return
        finally:
            self.key_input.clear()
        self.accept()

