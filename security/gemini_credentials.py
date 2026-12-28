"""Gemini anahtarını Windows Credential Manager'da kullanıcıya özel saklar."""

from __future__ import annotations

import ctypes
import os
from ctypes import wintypes
from pathlib import Path
from typing import Any

from app_config import get_app_paths


CREDENTIAL_TARGET = "MeetingMindAI/GeminiAPIKey"
CRED_TYPE_GENERIC = 1
CRED_PERSIST_LOCAL_MACHINE = 2
ERROR_NOT_FOUND = 1168


class GeminiCredentialError(RuntimeError):
    """Credential Manager kullanılamadığında hassas ayrıntı içermeyen hata."""


class _FILETIME(ctypes.Structure):
    _fields_ = [("dwLowDateTime", wintypes.DWORD), ("dwHighDateTime", wintypes.DWORD)]


class _CREDENTIALW(ctypes.Structure):
    _fields_ = [
        ("Flags", wintypes.DWORD),
        ("Type", wintypes.DWORD),
        ("TargetName", wintypes.LPWSTR),
        ("Comment", wintypes.LPWSTR),
        ("LastWritten", _FILETIME),
        ("CredentialBlobSize", wintypes.DWORD),
        ("CredentialBlob", ctypes.POINTER(ctypes.c_ubyte)),
        ("Persist", wintypes.DWORD),
        ("AttributeCount", wintypes.DWORD),
        ("Attributes", ctypes.c_void_p),
        ("TargetAlias", wintypes.LPWSTR),
        ("UserName", wintypes.LPWSTR),
    ]


class _WindowsCredentialApi:
    def __init__(self) -> None:
        if os.name != "nt":
            raise GeminiCredentialError("Windows Credential Manager yalnızca Windows'ta kullanılabilir.")
        try:
            self._advapi = ctypes.WinDLL("Advapi32.dll", use_last_error=True)
            self._kernel = ctypes.WinDLL("Kernel32.dll", use_last_error=True)
            self._advapi.CredReadW.argtypes = [
                wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                ctypes.POINTER(ctypes.POINTER(_CREDENTIALW)),
            ]
            self._advapi.CredReadW.restype = wintypes.BOOL
            self._advapi.CredWriteW.argtypes = [ctypes.POINTER(_CREDENTIALW), wintypes.DWORD]
            self._advapi.CredWriteW.restype = wintypes.BOOL
            self._advapi.CredDeleteW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD]
            self._advapi.CredDeleteW.restype = wintypes.BOOL
            self._advapi.CredFree.argtypes = [ctypes.c_void_p]
            self._advapi.CredFree.restype = None
        except (AttributeError, OSError):
            raise GeminiCredentialError("Windows Credential Manager API'sine erişilemedi.") from None

    def read(self, target: str) -> str | None:
        credential = ctypes.POINTER(_CREDENTIALW)()
        if not self._advapi.CredReadW(target, CRED_TYPE_GENERIC, 0, ctypes.byref(credential)):
            code = ctypes.get_last_error()
            if code == ERROR_NOT_FOUND:
                return None
            raise GeminiCredentialError("Gemini API anahtarı Windows Credential Manager'dan okunamadı.")
        try:
            item = credential.contents
            if not item.CredentialBlob or not item.CredentialBlobSize:
                return None
            raw = ctypes.string_at(item.CredentialBlob, item.CredentialBlobSize)
            try:
                value = raw.decode("utf-16-le").strip()
            except UnicodeError:
                raise GeminiCredentialError("Credential Manager'daki API anahtarı okunabilir biçimde değil.") from None
            return value or None
        finally:
            self._advapi.CredFree(credential)

    def write(self, target: str, secret: str) -> None:
        raw = secret.encode("utf-16-le")
        buffer = ctypes.create_string_buffer(raw, len(raw))
        credential = _CREDENTIALW()
        credential.Type = CRED_TYPE_GENERIC
        credential.TargetName = target
        credential.Comment = "MeetingMindAI Gemini API key"
        credential.CredentialBlobSize = len(raw)
        credential.CredentialBlob = ctypes.cast(buffer, ctypes.POINTER(ctypes.c_ubyte))
        credential.Persist = CRED_PERSIST_LOCAL_MACHINE
        credential.UserName = "Gemini API key"
        if not self._advapi.CredWriteW(ctypes.byref(credential), 0):
            raise GeminiCredentialError("Gemini API anahtarı Windows Credential Manager'a kaydedilemedi.")

    def delete(self, target: str) -> None:
        if not self._advapi.CredDeleteW(target, CRED_TYPE_GENERIC, 0):
            code = ctypes.get_last_error()
            if code != ERROR_NOT_FOUND:
                raise GeminiCredentialError("Gemini API anahtarı Windows Credential Manager'dan kaldırılamadı.")


class CredentialManagerStore:
    """Test edilebilir sarmalayıcı; varsayılan backend Windows API'sidir."""

    def __init__(self, backend: Any | None = None) -> None:
        self._backend = backend if backend is not None else _WindowsCredentialApi()

    def get_key(self) -> str | None:
        return self._backend.read(CREDENTIAL_TARGET)

    def has_key(self) -> bool:
        return self.get_key() is not None

    def save_key(self, value: str) -> None:
        if not isinstance(value, str) or not value.strip():
            raise GeminiCredentialError("API anahtarı boş olamaz.")
        try:
            self._backend.write(CREDENTIAL_TARGET, value.strip())
        except GeminiCredentialError:
            raise
        except Exception:
            raise GeminiCredentialError("Gemini API anahtarı güvenli depoya kaydedilemedi.") from None

    def remove_key(self) -> None:
        try:
            self._backend.delete(CREDENTIAL_TARGET)
        except GeminiCredentialError:
            raise
        except Exception:
            raise GeminiCredentialError("Gemini API anahtarı güvenli depodan kaldırılamadı.") from None


def get_gemini_api_key(
    *, project_root: Path | None = None, required: bool = True, packaged: bool | None = None,
    store: CredentialManagerStore | None = None,
) -> str | None:
    """Paket modunda yalnızca Credential Manager; geliştirmede .env uyumluluğu."""
    paths = get_app_paths(packaged=packaged, project_root=project_root)
    credential_store = store or CredentialManagerStore()
    # Credential Manager hatası özellikle dışarı taşar; sessizce plaintext'e dönülmez.
    key = credential_store.get_key()
    if key:
        return key

    if not paths.packaged:
        from dotenv import load_dotenv

        if paths.environment_file:
            load_dotenv(dotenv_path=paths.environment_file, override=False)
        key = os.environ.get("GEMINI_API_KEY")
        if key and key.strip():
            return key.strip()

    if required:
        raise GeminiCredentialError(
            "Gemini API anahtarı tanımlı değil. Ayarlar bölümünden yetkili anahtarınızı kaydedin."
        )
    return None


def create_gemini_client(
    *, http_options: Any | None = None, project_root: Path | None = None,
    api_key_override: str | None = None,
) -> Any:
    """Tüm ürün servisleri için ortak ve anahtarı göstermeyen Gemini istemci fabrikası."""
    from google import genai

    key = api_key_override or get_gemini_api_key(project_root=project_root)
    options: dict[str, Any] = {"api_key": key}
    if http_options is not None:
        options["http_options"] = http_options
    return genai.Client(**options)


def api_key_is_configured(*, packaged: bool | None = None, project_root: Path | None = None) -> bool:
    return get_gemini_api_key(packaged=packaged, project_root=project_root, required=False) is not None

