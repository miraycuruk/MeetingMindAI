# PyInstaller onedir: yalnız app.py ve çalışma anında erişilen modüller alınır.
# Kişisel veriler, dotenv dosyaları, fixture'lar ve test çıktıları datas olarak eklenmez.
from pathlib import Path
from importlib.util import find_spec
from PyInstaller.utils.hooks import collect_dynamic_libs

ROOT = Path(SPECPATH).resolve()
hiddenimports = [
    "_portaudiowpatch",
    "pyaudiowpatch",
    "numpy",
    "soxr",
    "google.genai",
    "google.genai.types",
    "google.auth",
    "websockets",
    "httpx2",
    "pydantic",
    "sqlite3",
    "_sqlite3",
]
if find_spec("certifi") is not None:
    hiddenimports.append("certifi")

# NumPy için PyInstaller'ın yerleşik hook'u numpy.libs'i toplar. SoXR wheel'i
# DLL'lerini paket dizininin yanındaki soxr.libs klasöründe taşıdığı için eklenir.
extra_binaries = []
try:
    extra_binaries.extend(collect_dynamic_libs("soxr"))
except (ImportError, OSError):
    pass
soxr_spec = find_spec("soxr")
if soxr_spec and soxr_spec.origin:
    soxr_lib_dir = Path(soxr_spec.origin).resolve().parent.parent / "soxr.libs"
    if soxr_lib_dir.is_dir():
        extra_binaries.extend((str(path), ".") for path in soxr_lib_dir.glob("*.dll"))

excludes = [
    "services.audio_capture_test",
    "services.audio_device_probe",
    "services.audio_preprocessing_test",
    "services.gemini_connection_test",
    "services.gemini_live_connection_test",
    "services.gemini_live_diagnostics",
    "services.gemini_live_dual_audio_test",
    "services.gemini_live_dual_connection_test",
    "services.gemini_live_microphone_test",
    "services.gemini_live_system_audio_test",
    "services.gemini_live_transcription_test",
    "services.gemini_optimized_transcription_test",
    "services.gemini_prompt_test",
    "services.gemini_transcription_test",
    "services.meeting_analysis_test",
]

a = Analysis(
    [str(ROOT / "app.py")],
    pathex=[str(ROOT)],
    binaries=extra_binaries,
    datas=[],
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=excludes,
    noarchive=False,
    optimize=1,
)
pyz = PYZ(a.pure)
exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="MeetingMindAI",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)
coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name="MeetingMindAI",
)
