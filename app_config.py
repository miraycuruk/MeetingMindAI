"""Uygulama kaynakları ve kullanıcı verileri için merkezi yollar."""

from __future__ import annotations

import logging
import os
import re
import sys
from dataclasses import dataclass
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any


def is_packaged() -> bool:
    return bool(getattr(sys, "frozen", False))


@dataclass(frozen=True)
class AppPaths:
    packaged: bool
    project_root: Path
    resource_root: Path
    app_root: Path
    database_dir: Path
    settings_dir: Path
    logs_dir: Path
    reports_dir: Path
    environment_file: Path | None

    @property
    def database_path(self) -> Path:
        return self.database_dir / "meetingmind.db"

    @property
    def vocabulary_path(self) -> Path:
        return self.settings_dir / "technical_vocabulary.json"

    @property
    def log_path(self) -> Path:
        return self.logs_dir / "meetingmind.log"

    def ensure_user_dirs(self) -> None:
        for path in (self.database_dir, self.settings_dir, self.logs_dir, self.reports_dir):
            path.mkdir(parents=True, exist_ok=True)


def resolve_app_paths(
    *,
    packaged: bool | None = None,
    project_root: Path | None = None,
    local_app_data: Path | None = None,
    roaming_app_data: Path | None = None,
    resource_root: Path | None = None,
    executable_path: Path | None = None,
) -> AppPaths:
    """Geliştirme yollarını korur; dondurulmuş uygulamayı LocalAppData'ya ayırır."""
    frozen = is_packaged() if packaged is None else bool(packaged)
    source_root = Path(project_root or Path(__file__).resolve().parent).resolve()
    local_base = Path(
        local_app_data or os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local")
    )
    roaming_base = Path(
        roaming_app_data or os.environ.get("APPDATA") or (Path.home() / "AppData" / "Roaming")
    )

    if frozen:
        exe = Path(executable_path or sys.executable).resolve()
        resources = Path(resource_root or getattr(sys, "_MEIPASS", exe.parent)).resolve()
        user_root = local_base / "MeetingMindAI"
        return AppPaths(
            packaged=True,
            project_root=source_root,
            resource_root=resources,
            app_root=exe.parent,
            database_dir=user_root / "database",
            settings_dir=user_root / "settings",
            logs_dir=user_root / "logs",
            reports_dir=user_root / "reports",
            environment_file=None,
        )

    return AppPaths(
        packaged=False,
        project_root=source_root,
        resource_root=source_root,
        app_root=source_root,
        database_dir=source_root / "database",
        settings_dir=roaming_base / "MeetingMindAI",
        logs_dir=source_root / "logs",
        reports_dir=source_root / "reports",
        environment_file=source_root / ".env",
    )


_SECRET_PATTERNS = (
    (re.compile(r"(?i)AIza[0-9A-Za-z_-]{20,}"), "[GİZLİ]"),
    (re.compile(r"(?i)(authorization\s*[:=]\s*(?:bearer\s+)?)[^\s,;]+"), r"\1[GİZLİ]"),
    (re.compile(r"(?i)([?&](?:key|api[_-]?key|token)=)[^&#\s]+"), r"\1[GİZLİ]"),
)


class _SafeLogFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        try:
            message = record.getMessage()
        except Exception:
            message = "Log mesajı biçimlendirilemedi."
        for pattern, replacement in _SECRET_PATTERNS:
            message = pattern.sub(replacement, message)
        record.msg = message
        record.args = ()
        # Exception metinleri istemci URL/header içerebilir; dosyaya stack trace yazma.
        record.exc_info = None
        record.exc_text = None
        return True


def configure_application_logging(paths: AppPaths) -> None:
    """Yalnız uygulama logger'larını sınırlı boyutlu UTF-8 dosyaya yönlendirir."""
    paths.logs_dir.mkdir(parents=True, exist_ok=True)
    parent = logging.getLogger("meetingmind")
    parent.handlers.clear()
    parent.setLevel(logging.INFO)
    parent.propagate = False
    handler = RotatingFileHandler(
        paths.log_path, maxBytes=2 * 1024 * 1024, backupCount=3, encoding="utf-8"
    )
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s [%(name)s] %(message)s"))
    handler.addFilter(_SafeLogFilter())
    parent.addHandler(handler)
    for name in tuple(logging.Logger.manager.loggerDict):
        if name.startswith("meetingmind."):
            child = logging.getLogger(name)
            child.handlers.clear()
            child.propagate = True
            child.setLevel(logging.INFO)


def close_application_logging() -> None:
    parent = logging.getLogger("meetingmind")
    for handler in parent.handlers[:]:
        handler.flush()
        handler.close()
        parent.removeHandler(handler)


def get_app_paths(**overrides: Any) -> AppPaths:
    return resolve_app_paths(**overrides)

