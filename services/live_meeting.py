"""İki kaynaklı, kullanıcı tarafından durdurulan Gemini Live toplantı servisi.

Servis UI veya dosya formatı bilmez. Senkron ``run`` metodu kendi asyncio
çalışma zamanını kurar; masaüstü katmanı bunu QThread içinde çalıştırmalıdır.
Mikrofon ve WASAPI loopback ayrı Gemini oturumlarına gönderilir. Ham ses diske
yazılmaz.
"""

from __future__ import annotations

import asyncio
import importlib.metadata
import queue
import threading
import time
from contextlib import AsyncExitStack
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import pyaudiowpatch as pyaudio
from google import genai
from google.genai import errors, types
from security.gemini_credentials import GeminiCredentialError, create_gemini_client
from services.audio_capture import (
    INPUT_QUEUE_CAPACITY,
    OUTPUT_QUEUE_CAPACITY,
    CHUNK_SECONDS,
    TARGET_RATE,
    TARGET_CHANNELS,
    TARGET_SAMPLE_WIDTH,
    SourceStats,
    AudioCaptureError,
    conversion_worker,
    make_capture_callback,
    resolve_audio_configuration,
)
from services.transcription import LiveTranscriptCollector
from services.technical_vocabulary import VocabularyError, normalize_terms


MODEL_NAME = "gemini-3.5-transcribe-live"
API_VERSION = "v1beta"
MIME_TYPE = "audio/pcm;rate=16000"
CONNECTION_TIMEOUT_SECONDS = 20
SEND_TIMEOUT_SECONDS = 15
WORKER_JOIN_TIMEOUT_SECONDS = 8
FINAL_POST_END_GRACE_SECONDS = 4.0
FINAL_QUIET_SECONDS = 1.5
MAX_FINAL_WAIT_SECONDS = FINAL_POST_END_GRACE_SECONDS + FINAL_QUIET_SECONDS
TIMEZONE_NAME = "Europe/Istanbul"


def _istanbul_zone() -> timezone | ZoneInfo:
    try:
        return ZoneInfo(TIMEZONE_NAME)
    except ZoneInfoNotFoundError:
        return timezone(timedelta(hours=3), name=TIMEZONE_NAME)


class LiveMeetingError(RuntimeError):
    """Güvenli hata mesajı ve eldeki kısmi toplantı verileri."""

    def __init__(self, message: str, result: LiveMeetingResult | None = None) -> None:
        super().__init__(message)
        self.result = result


class _BoundedAsyncContext:
    """Live context açma/kapatma işlemlerine ayrı güvenli sınırlar uygular."""

    def __init__(self, context: Any, timeout_seconds: float) -> None:
        self.context = context
        self.timeout_seconds = timeout_seconds

    async def __aenter__(self) -> Any:
        try:
            return await asyncio.wait_for(
                self.context.__aenter__(), timeout=self.timeout_seconds
            )
        except BaseException as exc:
            # __aenter__ iptal edilse bile SDK kısmi WebSocket açmış olabilir.
            try:
                await asyncio.wait_for(
                    self.context.__aexit__(type(exc), exc, exc.__traceback__),
                    timeout=min(5.0, self.timeout_seconds),
                )
            except BaseException:
                pass
            raise

    async def __aexit__(self, exc_type: Any, exc: Any, traceback: Any) -> Any:
        return await asyncio.wait_for(
            self.context.__aexit__(exc_type, exc, traceback),
            timeout=self.timeout_seconds,
        )


@dataclass(frozen=True)
class LiveMeetingResult:
    status: str
    started_at: str | None
    ended_at: str
    duration_seconds: float | None
    transcript_segments: tuple[dict[str, Any], ...]
    metrics: dict[str, Any]
    error: str | None = None


@dataclass
class SourceRuntime:
    source: str
    device: dict[str, Any]
    sample_rate: int
    channels: int
    session: Any
    event_callback: Callable[[dict[str, Any]], None]
    input_queue: queue.Queue[tuple[bytes, int, float]] = field(
        default_factory=lambda: queue.Queue(maxsize=INPUT_QUEUE_CAPACITY)
    )
    output_queue: queue.Queue[bytes] = field(
        default_factory=lambda: queue.Queue(maxsize=OUTPUT_QUEUE_CAPACITY)
    )
    stats: SourceStats = field(default_factory=SourceStats)
    stop_requested: threading.Event = field(default_factory=threading.Event)
    worker_done: threading.Event = field(default_factory=threading.Event)
    receiver_done: asyncio.Event = field(default_factory=asyncio.Event)
    completion_received: asyncio.Event = field(default_factory=asyncio.Event)
    worker_error: str | None = None
    sender_error: BaseException | None = None
    receiver_error: BaseException | None = None
    stream: Any = None
    worker: threading.Thread | None = None
    sender_task: asyncio.Task[None] | None = None
    receiver_task: asyncio.Task[None] | None = None
    final_segments: list[dict[str, Any]] = field(default_factory=list)
    token_usage: dict[str, int] = field(default_factory=dict)
    transcription: LiveTranscriptCollector = field(init=False)
    last_interim: str = ""
    last_final_monotonic: float | None = None
    first_transcription_at: float | None = None
    interim_count: int = 0
    audio_end_monotonic: float | None = None
    sent_chunk_count: int = 0

    def __post_init__(self) -> None:
        self.transcription = LiveTranscriptCollector(self.source)


def _notify(callback: Callable[[dict[str, Any]], None], kind: str, **values: Any) -> None:
    try:
        callback({"kind": kind, **values})
    except Exception:
        # UI bildirimi aksasa bile kaynakların kapatılması sürmelidir.
        pass


class LiveMeetingService:
    """Uçtan uca canlı yakalama/transkripsiyon; durdurma threading.Event ile istenir."""

    def __init__(
        self,
        *,
        microphone_index: int,
        output_index: int,
        consent_confirmed: bool = False,
        project_root: Path | None = None,
        stop_event: threading.Event | None = None,
        event_callback: Callable[[dict[str, Any]], None] | None = None,
        vocabulary_enabled: bool = False,
        vocabulary_terms: list[str] | None = None,
    ) -> None:
        self.microphone_index = int(microphone_index)
        self.output_index = int(output_index)
        self.consent_confirmed = bool(consent_confirmed)
        self.project_root = project_root or Path(__file__).resolve().parents[1]
        self.stop_event = stop_event or threading.Event()
        self.event_callback = event_callback or (lambda _event: None)
        self.vocabulary_enabled = bool(vocabulary_enabled)
        self.vocabulary_terms = normalize_terms(vocabulary_terms or [])
        self._started_iso: str | None = None
        self._started_monotonic: float | None = None
        self._capture_ended_iso: str | None = None
        self._capture_ended_monotonic: float | None = None
        self._capture_stopped_notified = False
        self._runtimes: dict[str, SourceRuntime] = {}
        self._records: list[dict[str, Any]] = []
        self._api_origin: float | None = None
        self._failure: str | None = None

    def request_stop(self) -> None:
        """Thread-safe: UI thread yalnızca bu olayı işaretler."""
        self.stop_event.set()
        _notify(self.event_callback, "status", text="Ses akışları güvenli biçimde durduruluyor…")

    def run(self) -> LiveMeetingResult:
        if not self.consent_confirmed:
            self._failure = "Ses yakalama ve Google Gemini'ye aktarım için açık kullanıcı onayı alınmadı."
            return self._make_result("consent_required")
        try:
            return asyncio.run(self._run_async())
        except KeyboardInterrupt:
            self._failure = "Toplantı işlemi kesildi; eldeki transkript kısmi olabilir."
            return self._make_result("interrupted")
        except Exception as exc:
            self._failure = self._safe_exception_message(exc)
            return self._make_result("failed")

    async def _run_async(self) -> LiveMeetingResult:
        pa: pyaudio.PyAudio | None = None
        client: genai.Client | None = None
        sessions = AsyncExitStack()
        tasks: list[asyncio.Task[Any]] = []
        failure_event = asyncio.Event()
        try:
            _notify(self.event_callback, "status", text="WASAPI aygıtları doğrulanıyor…")
            pa = pyaudio.PyAudio()
            mic, mic_format, output, loopback, system_format = resolve_audio_configuration(
                pa, self.microphone_index, self.output_index
            )

            try:
                client = create_gemini_client(
                    project_root=self.project_root,
                    http_options=types.HttpOptions(api_version=API_VERSION),
                )
            except GeminiCredentialError as exc:
                raise LiveMeetingError(str(exc)) from None
            except Exception as exc:
                raise LiveMeetingError(f"Gemini istemcisi oluşturulamadı ({type(exc).__name__}).") from None
            connect = getattr(getattr(client.aio, "live", None), "connect", None)
            if not callable(connect):
                raise LiveMeetingError("Kurulu google-genai SDK Live bağlantı API'sini sunmuyor.")
            sdk_ver = importlib.metadata.version("google-genai")
            _notify(
                self.event_callback,
                "status",
                text=f"Gemini Live bağlantıları açılıyor ({MODEL_NAME}, {API_VERSION}, SDK {sdk_ver})…",
            )

            async with sessions:
                live_sessions: dict[str, Any] = {}
                configs = (("MIC", mic, mic_format), ("SYSTEM", loopback, system_format))
                for source, _device, _audio_format in configs:
                    _notify(self.event_callback, "status", text=f"{source} Live bağlantısı açılıyor…")
                    try:
                        context = _BoundedAsyncContext(
                            connect(model=MODEL_NAME, config=self._live_config()),
                            CONNECTION_TIMEOUT_SECONDS,
                        )
                        live_sessions[source] = await sessions.enter_async_context(context)
                    except TimeoutError:
                        raise LiveMeetingError(f"{source} Gemini Live bağlantısı zaman aşımına uğradı.") from None
                    except Exception as exc:
                        if self.vocabulary_enabled and self._is_vocabulary_config_rejection(exc):
                            raise LiveMeetingError(
                                "Gemini Live API teknik terim sözlüğü yapılandırmasını reddetti. "
                                "Sözlük otomatik kapatılmadı; ayarlardan terimleri kontrol edin veya "
                                "sözlüğü devre dışı bırakıp yeni toplantı başlatın."
                            ) from None
                        raise

                if self.stop_event.is_set():
                    raise LiveMeetingError("Toplantı ses akışı başlamadan durduruldu.")

                self._runtimes = {
                    "MIC": SourceRuntime("MIC", mic, *mic_format, live_sessions["MIC"], self.event_callback),
                    "SYSTEM": SourceRuntime("SYSTEM", loopback, *system_format, live_sessions["SYSTEM"], self.event_callback),
                }
                sessions.push_async_callback(self._cleanup_active_resources, tasks)
                self._api_origin = time.perf_counter()
                for runtime in self._runtimes.values():
                    runtime.receiver_task = asyncio.create_task(
                        self._receiver(runtime, failure_event), name=f"{runtime.source.lower()}-receiver"
                    )
                    tasks.append(runtime.receiver_task)

                self._open_capture_streams(pa)
                for runtime in self._runtimes.values():
                    runtime.worker = threading.Thread(
                        target=conversion_worker,
                        args=(runtime,),
                        name=f"meeting-{runtime.source.lower()}-soxr",
                        daemon=False,
                    )
                    runtime.worker.start()

                # Önce stream'ler açılır, sonra PortAudio kaynakları sıralı başlatılır.
                self._started_monotonic = time.perf_counter()
                origin = _istanbul_zone()
                self._started_iso = datetime.now(origin).isoformat()
                start_reference = self._started_monotonic
                for source in ("MIC", "SYSTEM"):
                    runtime = self._runtimes[source]
                    runtime.stream.start_stream()
                    runtime.sender_task = asyncio.create_task(
                        self._sender(runtime, failure_event), name=f"{source.lower()}-sender"
                    )
                    tasks.append(runtime.sender_task)
                    _notify(
                        self.event_callback,
                        "source_started",
                        source=source,
                        device_name=str(runtime.device["name"]),
                        sample_rate=runtime.sample_rate,
                        channels=runtime.channels,
                    )
                _notify(
                    self.event_callback,
                    "meeting_started",
                    started_at=self._started_iso,
                    monotonic_origin=start_reference,
                    devices={
                        "MIC": str(mic["name"]),
                        "SYSTEM": str(loopback["name"]),
                    },
                    output_name=str(output["name"]),
                    output_index=self.output_index,
                    loopback_index=int(self._runtimes["SYSTEM"].device["index"]),
                    formats={
                        source: {
                            "sample_rate": runtime.sample_rate,
                            "channels": runtime.channels,
                            "sample_width_bits": TARGET_SAMPLE_WIDTH * 8,
                        }
                        for source, runtime in self._runtimes.items()
                    },
                    target_format={
                        "sample_rate": TARGET_RATE,
                        "channels": TARGET_CHANNELS,
                        "sample_width_bits": TARGET_SAMPLE_WIDTH * 8,
                        "chunk_milliseconds": int(CHUNK_SECONDS * 1000),
                    },
                )
                _notify(
                    self.event_callback,
                    "status",
                    text="KAYITTA — mikrofon ve seçili sistem çıkışı Gemini Live'a aktarılıyor.",
                )

                while not self.stop_event.is_set() and not failure_event.is_set():
                    if any(
                        task.done() and (task.cancelled() or task.exception() is not None)
                        for task in tasks
                    ):
                        failure_event.set()
                        break
                    await asyncio.sleep(0.100)

                if failure_event.is_set():
                    self._failure = self._read_failure()

                await self._stop_capture_streams()
                await self._finish_workers()
                await self._finish_senders()
                await self._wait_for_final_transcriptions()

                for runtime in self._runtimes.values():
                    if runtime.receiver_error is not None:
                        self._failure = self._failure or self._safe_exception_message(runtime.receiver_error)
                    if runtime.sender_error is not None:
                        self._failure = self._failure or self._safe_exception_message(runtime.sender_error)
                    if runtime.worker_error is not None:
                        self._failure = self._failure or f"{runtime.source} ses dönüşümü başarısız oldu ({runtime.worker_error})."
                    stats = runtime.stats.snapshot()
                    if (
                        stats["input_dropped_chunks"]
                        or stats["output_dropped_chunks"]
                        or stats["overflow_events"]
                    ):
                        self._failure = self._failure or (
                            f"{runtime.source} ses akışında kayıp chunk/frame veya PortAudio overflow oluştu."
                        )

                status = self._result_status()
                return self._make_result(status)
        except Exception as exc:
            self._failure = self._safe_exception_message(exc)
            return self._make_result("failed")
        finally:
            await self._cleanup_clients(pa, client)

    def _live_config(self) -> Any:
        transcription_options: dict[str, Any] = {
            "language_codes": ["tr-TR"],
            "mode": "VERBATIM",
        }
        if self.vocabulary_enabled and self.vocabulary_terms:
            transcription_options["custom_vocabulary"] = list(self.vocabulary_terms)
        return types.LiveConnectConfig(
            response_modalities=["TEXT"],
            input_audio_transcription=types.AudioTranscriptionConfig(**transcription_options),
        )

    @staticmethod
    def _is_vocabulary_config_rejection(exc: BaseException) -> bool:
        """Yalnızca bağlantıdaki config hatalarını sınıflandırır; ayrıntıyı kullanıcıya sızdırmaz."""
        status = getattr(exc, "code", None)
        response = getattr(exc, "response", None)
        if status is None and response is not None:
            status = getattr(response, "status_code", None) or getattr(response, "status", None)
        if str(status) in {"400", "422"}:
            return True
        name = type(exc).__name__.casefold()
        message = str(exc).casefold()
        return "validationerror" in name or (
            any(token in message for token in ("customvocabulary", "custom_vocabulary", "custom vocabulary"))
            and any(token in message for token in ("invalid", "unsupported", "unknown", "not allowed", "reject"))
        )

    def _open_capture_streams(self, pa: pyaudio.PyAudio) -> None:
        for runtime in self._runtimes.values():
            runtime.stream = pa.open(
                format=pyaudio.paInt16,
                channels=runtime.channels,
                rate=runtime.sample_rate,
                input=True,
                input_device_index=int(runtime.device["index"]),
                frames_per_buffer=max(1, int(runtime.sample_rate * CHUNK_SECONDS)),
                stream_callback=make_capture_callback(runtime),
                start=False,
            )

    async def _sender(self, runtime: SourceRuntime, failure_event: asyncio.Event) -> None:
        try:
            while not runtime.worker_done.is_set() or not runtime.output_queue.empty():
                try:
                    chunk = await asyncio.to_thread(runtime.output_queue.get, True, 0.100)
                except queue.Empty:
                    continue
                await asyncio.wait_for(
                    runtime.session.send_realtime_input(
                        audio=types.Blob(data=chunk, mime_type=MIME_TYPE)
                    ),
                    timeout=SEND_TIMEOUT_SECONDS,
                )
                runtime.stats.add(sent_frames=len(chunk) // TARGET_SAMPLE_WIDTH)
                runtime.sent_chunk_count += 1

            await asyncio.wait_for(
                runtime.session.send_realtime_input(audio_stream_end=True),
                timeout=SEND_TIMEOUT_SECONDS,
            )
            runtime.audio_end_monotonic = time.perf_counter()
            _notify(self.event_callback, "audio_end_sent", source=runtime.source)
            if runtime.worker_error:
                raise RuntimeError("audio conversion worker failed")
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            runtime.sender_error = exc
            failure_event.set()

    async def _receiver(self, runtime: SourceRuntime, failure_event: asyncio.Event) -> None:
        try:
            while True:
                had_message = False
                async for response in runtime.session.receive():
                    had_message = True
                    received_at = time.perf_counter()
                    parsed = runtime.transcription.consume(
                        response,
                        received_at_monotonic=received_at,
                        meeting_origin_monotonic=self._started_monotonic or received_at,
                    )
                    runtime.token_usage = dict(runtime.transcription.token_usage)
                    runtime.interim_count = runtime.transcription.interim_count
                    runtime.last_interim = runtime.transcription.last_interim_text
                    if parsed["turn_complete"] and runtime.audio_end_monotonic is not None:
                        runtime.completion_received.set()
                    for update in parsed["events"]:
                        if update["kind"] == "interim":
                            if runtime.first_transcription_at is None:
                                runtime.first_transcription_at = received_at
                            _notify(
                                self.event_callback,
                                "interim",
                                source=runtime.source,
                                timestamp_seconds=update["timestamp_seconds"],
                                text=update["text"],
                            )
                        elif update["kind"] == "final":
                            if runtime.first_transcription_at is None:
                                runtime.first_transcription_at = received_at
                            segment = {key: value for key, value in update.items() if key != "kind"}
                            runtime.final_segments.append(segment)
                            runtime.last_final_monotonic = received_at
                            runtime.last_interim = ""
                            self._records.append(segment)
                            _notify(self.event_callback, "final", **segment)
                if not had_message:
                    await asyncio.sleep(0.050)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            runtime.receiver_error = exc
            failure_event.set()
        finally:
            runtime.receiver_done.set()

    async def _stop_capture_streams(self) -> None:
        # İki callback üretimi de durdurulup kapatıldıktan sonra worker kuyruğu boşaltır.
        for runtime in self._runtimes.values():
            try:
                if runtime.stream is not None and runtime.stream.is_active():
                    runtime.stream.stop_stream()
            except Exception as exc:
                self._failure = self._failure or f"{runtime.source} stream durdurulamadı ({type(exc).__name__})."
        for runtime in self._runtimes.values():
            try:
                if runtime.stream is not None:
                    runtime.stream.close()
                    runtime.stream = None
            except Exception as exc:
                self._failure = self._failure or f"{runtime.source} stream kapatılamadı ({type(exc).__name__})."
        streams_closed = all(runtime.stream is None for runtime in self._runtimes.values())
        if self._started_monotonic is not None:
            if self._capture_ended_monotonic is None:
                self._capture_ended_monotonic = time.perf_counter()
                self._capture_ended_iso = datetime.now(_istanbul_zone()).isoformat()
            if streams_closed and not self._capture_stopped_notified:
                self._capture_stopped_notified = True
                _notify(
                    self.event_callback,
                    "capture_stopped",
                    duration_seconds=max(0.0, self._capture_ended_monotonic - self._started_monotonic),
                )
            elif not streams_closed:
                _notify(
                    self.event_callback,
                    "status",
                    text="Ses akışlarından biri doğrulanmış biçimde kapatılamadı; güvenli temizlik sürüyor…",
                )
        for runtime in self._runtimes.values():
            runtime.stop_requested.set()

    async def _finish_workers(self) -> None:
        for runtime in self._runtimes.values():
            if runtime.worker is None:
                runtime.worker_done.set()
                continue
            await asyncio.wait_for(
                asyncio.to_thread(runtime.worker.join, WORKER_JOIN_TIMEOUT_SECONDS),
                timeout=WORKER_JOIN_TIMEOUT_SECONDS + 1,
            )
            if runtime.worker.is_alive():
                runtime.worker_error = "worker_timeout"
                self._failure = self._failure or f"{runtime.source} ses işçisi zamanında kapanmadı."
            elif not runtime.input_queue.empty():
                runtime.worker_error = "input_queue_not_drained"
                self._failure = self._failure or f"{runtime.source} giriş kuyruğu boşaltılamadı."

    async def _finish_senders(self) -> None:
        senders = [runtime.sender_task for runtime in self._runtimes.values() if runtime.sender_task]
        if not senders:
            return
        done, pending = await asyncio.wait(senders, timeout=SEND_TIMEOUT_SECONDS + 2)
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
            self._failure = self._failure or "Ses sender görevi sonlandırma zaman aşımına uğradı."
        for task in done:
            if not task.cancelled() and task.exception() is not None:
                self._failure = self._failure or "Gemini Live ses gönderimi başarısız oldu."

    async def _wait_for_final_transcriptions(self) -> None:
        deadline = asyncio.get_running_loop().time() + MAX_FINAL_WAIT_SECONDS
        while asyncio.get_running_loop().time() < deadline:
            now = time.perf_counter()
            waiting = False
            for runtime in self._runtimes.values():
                if runtime.receiver_error is not None:
                    continue
                if runtime.last_final_monotonic is not None:
                    if now - runtime.last_final_monotonic < FINAL_QUIET_SECONDS:
                        waiting = True
                elif runtime.audio_end_monotonic is not None:
                    waiting = True
            if not waiting:
                return
            await asyncio.sleep(0.100)

    async def _cleanup_active_resources(self, tasks: list[asyncio.Task[Any]]) -> None:
        # Bu yol hata/iptal sırasında da callback ve thread kaynaklarını toplar.
        try:
            await self._stop_capture_streams()
        except Exception:
            pass
        joins = [
            asyncio.to_thread(runtime.worker.join, WORKER_JOIN_TIMEOUT_SECONDS)
            for runtime in self._runtimes.values()
            if runtime.worker is not None and runtime.worker.is_alive()
        ]
        if joins:
            try:
                await asyncio.wait_for(asyncio.gather(*joins, return_exceptions=True), timeout=WORKER_JOIN_TIMEOUT_SECONDS + 1)
            except Exception:
                pass
        for task in tasks:
            if not task.done():
                task.cancel()
        if tasks:
            try:
                await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), timeout=3)
            except Exception:
                pass

    async def _cleanup_clients(
        self,
        pa: pyaudio.PyAudio | None,
        client: genai.Client | None,
    ) -> None:
        if client is not None:
            try:
                await asyncio.wait_for(client.aio.aclose(), timeout=5)
            except Exception:
                pass
        if pa is not None:
            try:
                pa.terminate()
            except Exception:
                pass

    def _read_failure(self) -> str | None:
        for runtime in self._runtimes.values():
            if runtime.receiver_error is not None:
                return f"{runtime.source} Gemini Live yanıt alımı başarısız oldu ({type(runtime.receiver_error).__name__})."
            if runtime.sender_error is not None:
                return f"{runtime.source} Gemini Live ses gönderimi başarısız oldu ({type(runtime.sender_error).__name__})."
            if runtime.worker_error:
                return f"{runtime.source} ses dönüşümü başarısız oldu ({runtime.worker_error})."
        return "Canlı toplantı akışı beklenmedik biçimde kesildi."

    @staticmethod
    def _safe_exception_message(exc: BaseException) -> str:
        if isinstance(exc, (LiveMeetingError, AudioCaptureError)):
            return str(exc)
        if isinstance(exc, errors.APIError):
            status = getattr(exc, "code", None)
            if str(status) == "429":
                return "Gemini kota veya hız sınırı nedeniyle isteği reddetti."
            if str(status) in {"401", "403"}:
                return "Gemini erişim veya yetkilendirme hatası oluştu."
            return f"Gemini Live API hatası (HTTP {status or 'bilinmiyor'})."
        name = type(exc).__name__
        if isinstance(exc, TimeoutError) or "timeout" in name.casefold():
            return "Canlı toplantı bağlantısı veya aktarımı zaman aşımına uğradı."
        if any(token in name.casefold() for token in ("connect", "network", "websocket", "invalidstatus")):
            return f"Gemini Live bağlantısı başarısız oldu ({name})."
        return f"Canlı toplantı başarısız oldu ({name}); hassas ayrıntılar gizlendi."

    def _result_status(self) -> str:
        if self._failure:
            return "failed_partial" if self._records else "failed"
        if any(runtime.last_interim and not runtime.final_segments for runtime in self._runtimes.values()):
            return "completed_incomplete_transcript"
        if not self._records:
            return "completed_no_transcript"
        return "completed"

    def _make_result(self, status: str) -> LiveMeetingResult:
        ended = self._capture_ended_iso or datetime.now(_istanbul_zone()).isoformat()
        duration = (
            max(0.0, (self._capture_ended_monotonic or time.perf_counter()) - self._started_monotonic)
            if self._started_monotonic is not None
            else None
        )
        metrics: dict[str, Any] = {}
        for source in ("MIC", "SYSTEM"):
            runtime = self._runtimes.get(source)
            if runtime is None:
                metrics[source] = {"measurable": False}
                continue
            stats = runtime.stats.snapshot()
            first_callback = stats["first_callback_at"]
            first_transcription = (
                max(0.0, runtime.first_transcription_at - self._started_monotonic)
                if runtime.first_transcription_at is not None and self._started_monotonic is not None
                else None
            )
            metrics[source] = {
                "measurable": True,
                "device_name": str(runtime.device["name"]),
                "capture_sample_rate": runtime.sample_rate,
                "capture_channels": runtime.channels,
                "captured_duration_seconds": stats["captured_frames"] / runtime.sample_rate,
                "sent_duration_seconds": stats["sent_frames"] / TARGET_RATE,
                "first_callback_seconds": (
                    max(0.0, first_callback - self._started_monotonic)
                    if first_callback is not None and self._started_monotonic is not None
                    else None
                ),
                "first_transcription_timestamp_seconds": first_transcription,
                "conversion_seconds": stats["conversion_seconds"],
                "input_queue_max": stats["max_input_queue"],
                "output_queue_max": stats["max_output_queue"],
                "input_dropped_chunks": stats["input_dropped_chunks"],
                "input_dropped_frames": stats["input_dropped_frames"],
                "output_dropped_chunks": stats["output_dropped_chunks"],
                "output_dropped_frames": stats["output_dropped_frames"],
                "portaudio_overflow_events": stats["overflow_events"],
                "audio_stream_end_sent": runtime.audio_end_monotonic is not None,
                "interim_count": runtime.interim_count,
                "final_count": len(runtime.final_segments),
                "token_usage": runtime.token_usage or None,
            }
        return LiveMeetingResult(
            status=status,
            started_at=self._started_iso,
            ended_at=ended,
            duration_seconds=duration,
            transcript_segments=tuple(self._records),
            metrics=metrics,
            error=self._failure,
        )

