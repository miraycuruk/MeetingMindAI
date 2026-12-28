"""MeetingMind AI masaüstü uygulamasının başlangıç noktası."""

import sys

from PySide6.QtWidgets import QApplication, QMessageBox

from app_config import configure_application_logging, get_app_paths, close_application_logging
from data_access.meeting_repository import MeetingDataError
from data_access.sqlite_meeting_repository import SQLiteMeetingRepository
from security.gemini_credentials import (
    CredentialManagerStore,
    GeminiCredentialError,
    api_key_is_configured,
)
from ui.api_key_dialog import FirstRunApiKeyDialog
from ui.main_window import MainWindow
from ui.styles import APP_STYLESHEET


def main() -> int:
    app = QApplication(sys.argv)
    app.setApplicationName("MeetingMind AI")
    app.setStyle("Fusion")
    app.setStyleSheet(APP_STYLESHEET)

    paths = get_app_paths()
    try:
        paths.ensure_user_dirs()
        configure_application_logging(paths)
    except OSError:
        QMessageBox.critical(None, "Uygulama başlatılamadı", "Kullanıcı veri dizinleri oluşturulamadı.")
        return 1
    app.aboutToQuit.connect(close_application_logging)

    repository = SQLiteMeetingRepository()
    try:
        repository.initialize_and_migrate()
        meetings = repository.load_meetings()
        actions = repository.list_actions()
    except MeetingDataError as exc:
        QMessageBox.critical(None, "Toplantı verisi okunamadı", str(exc))
        return 1

    window = MainWindow(meetings, actions, repository)
    window.show()
    if paths.packaged:
        try:
            if not api_key_is_configured(packaged=True):
                FirstRunApiKeyDialog(CredentialManagerStore(), window).exec()
        except GeminiCredentialError:
            QMessageBox.information(
                window,
                "Gemini yapılandırması gerekli",
                "Güvenli anahtar deposuna erişilemedi. Yerel toplantı geçmişi kullanılabilir; "
                "AI özellikleri anahtar güvenli biçimde kaydedilene kadar devre dışıdır.",
            )
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
