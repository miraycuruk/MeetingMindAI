"""Arayüz sayfalarında paylaşılan küçük görsel yardımcılar."""

from __future__ import annotations

from typing import Any

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QFrame, QLabel, QVBoxLayout, QWidget


def card(parent: QWidget | None = None, spacing: int = 10) -> tuple[QFrame, QVBoxLayout]:
    frame = QFrame(parent)
    frame.setProperty("card", True)
    layout = QVBoxLayout(frame)
    layout.setContentsMargins(16, 14, 16, 14)
    layout.setSpacing(spacing)
    return frame, layout


def label(text: str, object_name: str | None = None, parent: QWidget | None = None) -> QLabel:
    result = QLabel(text, parent)
    result.setWordWrap(True)
    if object_name:
        result.setObjectName(object_name)
    return result


def empty_state(title: str, detail: str) -> QWidget:
    widget = QWidget()
    layout = QVBoxLayout(widget)
    layout.setAlignment(Qt.AlignmentFlag.AlignCenter)
    heading = label(title, "sectionTitle")
    heading.setAlignment(Qt.AlignmentFlag.AlignCenter)
    message = label(detail, "muted")
    message.setAlignment(Qt.AlignmentFlag.AlignCenter)
    layout.addWidget(heading)
    layout.addWidget(message)
    return widget


def as_list(value: Any) -> list[dict[str, Any]]:
    """Görüntüleme sırasında beklenmeyen tekil alanları güvenle boşaltır."""
    if not isinstance(value, list):
        return []
    return [item for item in value if isinstance(item, dict)]


def display_value(value: Any, fallback: str = "Belirtilmedi") -> str:
    if value is None or value == "":
        return fallback
    if isinstance(value, str) and value.upper() == "SELF":
        return "Ben"
    return str(value)
