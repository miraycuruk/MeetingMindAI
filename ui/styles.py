"""Uygulama genelinde kullanılan açık tema ve bileşen stilleri."""

APP_STYLESHEET = """
QWidget {
    color: #202637;
    font-family: "Segoe UI";
    font-size: 10pt;
}
QMainWindow, QDialog { background: #f5f6fa; }
QFrame#topBar { background: #ffffff; border-bottom: 1px solid #e7e9f0; }
QFrame#sidebar { background: #ffffff; border-right: 1px solid #e7e9f0; }
QFrame[card="true"] {
    background: #ffffff;
    border: 1px solid #e7e9f0;
    border-radius: 12px;
}
QLabel#brand { color: #292e43; font-size: 15pt; font-weight: 700; }
QLabel#pageTitle { color: #202637; font-size: 21pt; font-weight: 700; }
QLabel#muted { color: #737b8d; }
QLabel#sectionTitle { color: #30374a; font-size: 12pt; font-weight: 650; }
QPushButton {
    background: #ffffff; border: 1px solid #dfe2eb; border-radius: 8px;
    padding: 8px 13px; color: #343b50;
}
QPushButton:hover { background: #f3f1ff; border-color: #c9c1f2; }
QPushButton:checked, QPushButton#primaryButton {
    background: #6554c0; color: #ffffff; border-color: #6554c0;
}
QPushButton:disabled { color: #9ba1af; background: #f0f1f4; }
QLineEdit, QComboBox {
    background: #ffffff; border: 1px solid #dfe2eb; border-radius: 8px;
    padding: 8px 10px; min-height: 20px;
}
QLineEdit:focus, QComboBox:focus { border-color: #8274d0; }
QListWidget { background: transparent; border: none; outline: none; }
QListWidget::item { padding: 11px; border-radius: 8px; }
QListWidget::item:selected { background: #eeecfb; color: #433794; }
QTabWidget::pane { background: transparent; border: none; }
QTabBar::tab { padding: 10px 14px; color: #737b8d; }
QTabBar::tab:selected { color: #5142a3; border-bottom: 2px solid #6554c0; }
QScrollArea { border: none; background: transparent; }
QCheckBox { spacing: 8px; }
QSplitter::handle { background: #edf0f5; width: 5px; }
"""
