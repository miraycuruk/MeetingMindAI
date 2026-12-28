"""Windows WASAPI cihaz keşfi ve gerçek zamanlı PCM dönüştürme katmanı.

Bu modül Gemini veya Qt bilmez. Yakalama callback'i sadece sınırlı giriş
kuyruğuna aktarır; kanal dönüşümü ve stateful SoXR işi ayrı worker thread'inde
yürür. Ham ses dosyası yazılmaz.
"""

from __future__ import annotations

import queue
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Protocol

import numpy as np
import pyaudiowpatch as pyaudio
import soxr


TARGET_RATE = 16_000
TARGET_CHANNELS = 1
TARGET_SAMPLE_WIDTH = 2
CHUNK_SECONDS = 0.100
CHUNK_FRAMES = int(TARGET_RATE * CHUNK_SECONDS)
CHUNK_BYTES = CHUNK_FRAMES * TARGET_SAMPLE_WIDTH
INPUT_QUEUE_CAPACITY = 50
OUTPUT_QUEUE_CAPACITY = 50


class AudioCaptureError(RuntimeError):
    """WASAPI cihaz keşfi veya PCM yakalama yapılandırma hatası."""


@dataclass
class SourceStats:
    lock: threading.Lock = field(default_factory=threading.Lock)
    captured_frames: int = 0
    active_frames: int = 0
    input_dropped_chunks: int = 0
    input_dropped_frames: int = 0
    max_input_queue: int = 0
    overflow_events: int = 0
    converted_frames: int = 0
    output_dropped_chunks: int = 0
    output_dropped_frames: int = 0
    max_output_queue: int = 0
    sent_frames: int = 0
    conversion_seconds: float = 0.0
    max_pending_bytes: int = 0
    first_callback_at: float | None = None
    last_active_at: float | None = None

    def add(self, **values: int | float) -> None:
        with self.lock:
            for key, value in values.items():
                setattr(self, key, getattr(self, key) + value)

    def maximum(self, key: str, value: int) -> None:
        with self.lock:
            setattr(self, key, max(getattr(self, key), value))

    def mark_callback(self, at: float) -> None:
        with self.lock:
            if self.first_callback_at is None:
                self.first_callback_at = at

    def mark_active(self, at: float, frames: int) -> None:
        with self.lock:
            self.active_frames += frames
            if self.last_active_at is None or at > self.last_active_at:
                self.last_active_at = at

    def snapshot(self) -> dict[str, int | float | None]:
        with self.lock:
            names = (
                "captured_frames", "active_frames", "input_dropped_chunks",
                "input_dropped_frames", "max_input_queue", "overflow_events",
                "converted_frames", "output_dropped_chunks", "output_dropped_frames",
                "max_output_queue", "sent_frames", "conversion_seconds",
                "max_pending_bytes", "first_callback_at", "last_active_at",
            )
            return {name: getattr(self, name) for name in names}


class CaptureRuntime(Protocol):
    source: str
    device: dict[str, Any]
    sample_rate: int
    channels: int
    input_queue: queue.Queue[tuple[bytes, int, float]]
    output_queue: queue.Queue[bytes]
    stats: SourceStats
    stop_requested: threading.Event
    worker_done: threading.Event
    worker_error: str | None


def _normalize_loopback_name(name: str) -> str:
    result = name.strip()
    suffix = " [Loopback]"
    if result.casefold().endswith(suffix.casefold()):
        result = result[: -len(suffix)]
    return result.strip().casefold()


def _find_loopback(
    pa: pyaudio.PyAudio,
    output: dict[str, Any],
    loopbacks: list[dict[str, Any]],
) -> dict[str, Any]:
    matches = [
        item for item in loopbacks
        if _normalize_loopback_name(str(item["name"])) == _normalize_loopback_name(str(output["name"]))
    ]
    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1:
        raise AudioCaptureError("Seçilen çıkış için birden fazla WASAPI loopback bulundu.")
    try:
        candidate = pa.get_wasapi_loopback_analogue_by_dict(output)
    except Exception:
        raise AudioCaptureError("Seçilen WASAPI çıkışının loopback aygıtı bulunamadı.") from None
    result = next(
        (item for item in loopbacks if int(item["index"]) == int(candidate["index"])),
        None,
    )
    if result is None:
        raise AudioCaptureError("Eşlenen loopback WASAPI aygıt listesinde bulunamadı.")
    return result


def list_wasapi_devices() -> dict[str, Any]:
    """Mikrofonları ve loopback eşleşmesi doğrulanmış çıkışları listeler."""
    pa = pyaudio.PyAudio()
    try:
        host_index = int(pa.get_host_api_info_by_type(pyaudio.paWASAPI)["index"])
        devices = [pa.get_device_info_by_index(i) for i in range(pa.get_device_count())]
        microphones = [
            item for item in devices
            if int(item["hostApi"]) == host_index
            and int(item["maxInputChannels"]) > 0
            and not bool(item.get("isLoopbackDevice", False))
            and not str(item["name"]).casefold().endswith("[loopback]")
        ]
        outputs = [
            item for item in devices
            if int(item["hostApi"]) == host_index
            and int(item["maxOutputChannels"]) > 0
            and not bool(item.get("isLoopbackDevice", False))
        ]
        loopbacks = [
            item for item in pa.get_loopback_device_info_generator()
            if int(item["hostApi"]) == host_index
        ]
        if not microphones:
            raise AudioCaptureError("WASAPI altında mikrofon girişi bulunamadı.")
        if not outputs or not loopbacks:
            raise AudioCaptureError("WASAPI çıkış veya loopback aygıtı bulunamadı.")

        default_mic_index = int(pa.get_default_wasapi_device(d_in=True)["index"])
        default_output_index = int(pa.get_default_wasapi_device(d_out=True)["index"])
        mic_options = [
            {
                "index": int(item["index"]),
                "name": str(item["name"]),
                "channels": int(item["maxInputChannels"]),
                "sample_rate": int(round(float(item["defaultSampleRate"]))),
                "is_default": int(item["index"]) == default_mic_index,
            }
            for item in microphones
        ]
        output_options: list[dict[str, Any]] = []
        for output in outputs:
            try:
                loopback = _find_loopback(pa, output, loopbacks)
            except AudioCaptureError:
                continue
            output_options.append(
                {
                    "index": int(output["index"]),
                    "name": str(output["name"]),
                    "channels": int(output["maxOutputChannels"]),
                    "sample_rate": int(round(float(output["defaultSampleRate"]))),
                    "is_default": int(output["index"]) == default_output_index,
                    "loopback_index": int(loopback["index"]),
                    "loopback_name": str(loopback["name"]),
                    "loopback_channels": int(loopback["maxInputChannels"]),
                    "loopback_sample_rate": int(round(float(loopback["defaultSampleRate"]))),
                }
            )
        if not output_options:
            raise AudioCaptureError("WASAPI çıkışlarıyla eşleşen loopback aygıtı bulunamadı.")
        return {"microphones": mic_options, "outputs": output_options}
    except AudioCaptureError:
        raise
    except Exception as exc:
        raise AudioCaptureError(f"WASAPI aygıtları listelenemedi ({type(exc).__name__}).") from None
    finally:
        try:
            pa.terminate()
        except Exception:
            pass


def _supported_format(pa: pyaudio.PyAudio, device: dict[str, Any]) -> tuple[int, int]:
    max_channels = int(device["maxInputChannels"])
    preferred_channels = min(2, max_channels)
    rates = list(dict.fromkeys([
        int(round(float(device["defaultSampleRate"]))),
        48_000, 44_100, 32_000, 24_000, 22_050, 16_000,
    ]))
    for rate in rates:
        for channels in dict.fromkeys([preferred_channels, 1]):
            if channels <= 0:
                continue
            try:
                supported = pa.is_format_supported(
                    rate,
                    input_device=int(device["index"]),
                    input_channels=channels,
                    input_format=pyaudio.paInt16,
                )
            except (ValueError, OSError):
                supported = False
            if supported:
                return rate, channels
    raise AudioCaptureError(f"{device['name']} PCM16 giriş biçimi desteklemiyor.")


def resolve_audio_configuration(
    pa: pyaudio.PyAudio,
    microphone_index: int,
    output_index: int,
) -> tuple[dict[str, Any], tuple[int, int], dict[str, Any], dict[str, Any], tuple[int, int]]:
    host_index = int(pa.get_host_api_info_by_type(pyaudio.paWASAPI)["index"])
    devices = [pa.get_device_info_by_index(i) for i in range(pa.get_device_count())]
    microphones = [
        item for item in devices
        if int(item["hostApi"]) == host_index
        and int(item["maxInputChannels"]) > 0
        and not bool(item.get("isLoopbackDevice", False))
        and not str(item["name"]).casefold().endswith("[loopback]")
    ]
    outputs = [
        item for item in devices
        if int(item["hostApi"]) == host_index
        and int(item["maxOutputChannels"]) > 0
        and not bool(item.get("isLoopbackDevice", False))
    ]
    microphone = next((item for item in microphones if int(item["index"]) == microphone_index), None)
    output = next((item for item in outputs if int(item["index"]) == output_index), None)
    if microphone is None:
        raise AudioCaptureError("Seçilen mikrofon artık kullanılabilir WASAPI aygıtları arasında değil.")
    if output is None:
        raise AudioCaptureError("Seçilen ses çıkışı artık kullanılabilir WASAPI aygıtları arasında değil.")
    loopbacks = [
        item for item in pa.get_loopback_device_info_generator()
        if int(item["hostApi"]) == host_index
    ]
    loopback = _find_loopback(pa, output, loopbacks)
    return microphone, _supported_format(pa, microphone), output, loopback, _supported_format(pa, loopback)


def make_capture_callback(runtime: CaptureRuntime):
    """PortAudio callback'inde ağır işlem yapmadan sınırlı kuyruğa kopyalar."""
    def callback(
        in_data: bytes | None,
        frame_count: int,
        time_info: dict[str, float],
        status_flags: int,
    ) -> tuple[None, int]:
        del time_info
        if runtime.stop_requested.is_set():
            return None, pyaudio.paComplete
        now = time.perf_counter()
        runtime.stats.mark_callback(now)
        overflow_flag = getattr(pyaudio, "paInputOverflow", 0)
        if overflow_flag and status_flags & overflow_flag:
            runtime.stats.add(overflow_events=1)
        raw = bytes(in_data or b"")
        runtime.stats.add(captured_frames=frame_count)
        try:
            runtime.input_queue.put_nowait((raw, frame_count, now))
            runtime.stats.maximum("max_input_queue", runtime.input_queue.qsize())
        except queue.Full:
            runtime.stats.add(input_dropped_chunks=1, input_dropped_frames=frame_count)
        return None, pyaudio.paContinue

    return callback


def _offer_output(runtime: CaptureRuntime, data: bytes) -> None:
    if not data:
        return
    try:
        runtime.output_queue.put_nowait(data)
        runtime.stats.maximum("max_output_queue", runtime.output_queue.qsize())
    except queue.Full:
        runtime.stats.add(
            output_dropped_chunks=1,
            output_dropped_frames=len(data) // TARGET_SAMPLE_WIDTH,
        )


def conversion_worker(runtime: CaptureRuntime) -> None:
    """Stereo-mono ve stateful anti-aliasing SRC; callback thread'inden ayrıdır."""
    resampler = None
    pending = bytearray()

    def emit_full() -> None:
        while len(pending) >= CHUNK_BYTES:
            chunk = bytes(pending[:CHUNK_BYTES])
            del pending[:CHUNK_BYTES]
            _offer_output(runtime, chunk)

    def convert(raw: bytes, callback_at: float) -> None:
        if not raw:
            return
        started = time.perf_counter()
        samples = np.frombuffer(raw, dtype=np.int16)
        if samples.size % runtime.channels:
            raise ValueError("Ses chunk'ı PCM kanal çerçevesiyle hizalı değil.")
        frames = samples.reshape(-1, runtime.channels)
        mono = (
            frames[:, 0].astype(np.float32)
            if runtime.channels == 1
            else frames.astype(np.float32).mean(axis=1, dtype=np.float32)
        )
        active = int(np.count_nonzero(np.abs(mono) > 512))
        if active >= max(1, len(mono) // 10):
            runtime.stats.mark_active(callback_at, active)
        converted = resampler.resample_chunk(mono, last=False) if resampler else mono
        pcm16 = np.clip(np.rint(converted), -32768, 32767).astype(np.int16)
        pending.extend(pcm16.tobytes())
        runtime.stats.add(
            converted_frames=len(pcm16),
            conversion_seconds=time.perf_counter() - started,
        )
        runtime.stats.maximum("max_pending_bytes", len(pending))
        emit_full()

    try:
        if runtime.sample_rate != TARGET_RATE:
            resampler = soxr.ResampleStream(
                runtime.sample_rate,
                TARGET_RATE,
                TARGET_CHANNELS,
                dtype="float32",
                quality="HQ",
            )
        while not runtime.stop_requested.is_set() or not runtime.input_queue.empty():
            try:
                raw, _frames, callback_at = runtime.input_queue.get(timeout=0.100)
            except queue.Empty:
                continue
            convert(raw, callback_at)
        if resampler is not None:
            started = time.perf_counter()
            tail = resampler.resample_chunk(np.empty(0, dtype=np.float32), last=True)
            pcm16 = np.clip(np.rint(tail), -32768, 32767).astype(np.int16)
            pending.extend(pcm16.tobytes())
            runtime.stats.add(
                converted_frames=len(pcm16),
                conversion_seconds=time.perf_counter() - started,
            )
            runtime.stats.maximum("max_pending_bytes", len(pending))
            emit_full()
        if pending:
            _offer_output(runtime, bytes(pending))
            pending.clear()
    except Exception as exc:
        runtime.worker_error = type(exc).__name__
    finally:
        runtime.worker_done.set()

