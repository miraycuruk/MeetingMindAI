"""Kalıcı, UTF-8 teknik terim sözlüğü ve Gemini sınır doğrulaması."""

from __future__ import annotations

import json
import re
import tempfile
from pathlib import Path
from typing import Any

from app_config import get_app_paths

MAX_VOCABULARY_TERMS = 1000  # Gemini Live customVocabulary için belgelenen üst sınır.
DEFAULT_TERMS = (
    "ETL", "ELT", "ODI", "Oracle", "SQL", "PL/SQL", "MSSQL", "DWH", "ODS", "Datamart",
    "Data Warehouse", "Data Lake", "Pipeline", "CDC", "Mapping", "Package", "Scenario",
    "Load Plan", "Knowledge Module", "IKM", "LKM", "CKM", "JKM", "Topology", "Operator",
    "Designer", "Agent", "MERGE", "TRUNCATE", "INSERT", "UPDATE", "DELETE", "Partition",
    "Index", "Tablespace", "Fact", "Dimension", "Surrogate Key", "Primary Key", "Foreign Key",
    "SCD Type 1", "SCD Type 2", "Incremental Load", "Full Load", "Staging", "Source", "Target",
    "Lookup", "Transformation", "Execution Plan", "Explain Plan", "Parallel", "Hint", "Optimizer",
    "Statistics", "Power BI", "OBIEE", "OAS", "Dashboard", "Dataset", "Semantic Model", "Deploy",
    "Deployment", "Commit", "Rollback", "UAT", "Prod", "Preprod", "Debug", "Daily", "Sprint",
    "Backlog", "Jira", "Scrum", "Task", "Bug", "Blocker", "Mutabakat", "Mizan", "Bakiye",
    "Muhasebe", "Finansal Raporlama", "Müşteri Segmentasyonu",
)


class VocabularyError(ValueError):
    """Sözlük içeriği API sınırlarına veya biçimine uymuyor."""


def normalize_terms(values: Any) -> list[str]:
    if not isinstance(values, (list, tuple)):
        raise VocabularyError("Teknik terimler liste biçiminde olmalı.")
    terms: list[str] = []
    seen: set[str] = set()
    for value in values:
        if not isinstance(value, str):
            raise VocabularyError("Her sözlük terimi metin olmalı.")
        term = re.sub(r"\s+", " ", value).strip()
        if not term:
            continue
        key = term.casefold()
        if key not in seen:
            seen.add(key)
            terms.append(term)
    if len(terms) > MAX_VOCABULARY_TERMS:
        raise VocabularyError(f"Gemini Live en fazla {MAX_VOCABULARY_TERMS} terim kabul ediyor.")
    return terms


class TechnicalVocabularyStore:
    """Sözlük ayarını kullanıcı AppData altında atomik UTF-8 JSON olarak saklar."""

    def __init__(self, path: Path | None = None) -> None:
        self.path = path or get_app_paths().vocabulary_path

    def load(self) -> dict[str, Any]:
        try:
            payload = json.loads(self.path.read_text(encoding="utf-8"))
            if not isinstance(payload, dict):
                raise ValueError
            terms = normalize_terms(payload.get("terms", DEFAULT_TERMS))
            enabled = payload.get("enabled", True)
            if not isinstance(enabled, bool):
                raise ValueError
            return {"enabled": enabled, "terms": terms}
        except FileNotFoundError:
            return {"enabled": True, "terms": list(DEFAULT_TERMS)}
        except (OSError, UnicodeError, json.JSONDecodeError, ValueError, VocabularyError):
            raise VocabularyError("Teknik terim sözlüğü okunamadı; Ayarlar bölümünden yeniden kaydedin.") from None

    def save(self, terms: Any, *, enabled: bool) -> dict[str, Any]:
        if not isinstance(enabled, bool):
            raise VocabularyError("Sözlük etkinlik değeri geçersiz.")
        normalized = normalize_terms(terms)
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            fd, temporary_name = tempfile.mkstemp(prefix=".technical-vocabulary-", suffix=".tmp", dir=self.path.parent)
        except OSError:
            raise VocabularyError("Teknik terim sözlüğü için kullanıcı ayar dosyası oluşturulamadı.") from None
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
                json.dump({"enabled": enabled, "terms": normalized}, handle, ensure_ascii=False, indent=2)
                handle.write("\n")
                handle.flush()
                os.fsync(handle.fileno())
            Path(temporary_name).replace(self.path)
        except OSError:
            try:
                Path(temporary_name).unlink(missing_ok=True)
            except OSError:
                pass
            raise VocabularyError("Teknik terim sözlüğü diske kaydedilemedi.") from None
        except Exception:
            try:
                Path(temporary_name).unlink(missing_ok=True)
            except OSError:
                pass
            raise
        return {"enabled": enabled, "terms": normalized}


__all__ = ["DEFAULT_TERMS", "MAX_VOCABULARY_TERMS", "TechnicalVocabularyStore", "VocabularyError", "normalize_terms"]
