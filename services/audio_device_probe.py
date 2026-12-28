"""Non-saving diagnostic for opening microphone and WASAPI loopback streams.

Audio callback data is discarded immediately. No audio files are created.
The script does not run on import; execute it explicitly for a controlled test.
"""
from __future__ import annotations

import time
import traceback

import pyaudiowpatch as pyaudio


SAMPLE_RATE = 48_000
CHANNELS = 2
SAMPLE_FORMAT = pyaudio.paInt16
FRAMES_PER_BUFFER = 1_024
TEST_SECONDS = 3

DEVICES = (
    ("Mikrofon", 9),
    ("WASAPI loopback", 10),
)


def make_discard_callback(stats: dict):
    """Count callback frames while discarding the actual audio data."""

    def callback(in_data, frame_count, time_info, status_flags):
        del in_data, time_info
        stats["callbacks"] += 1
        stats["frames"] += frame_count
        if status_flags:
            stats["status_flags"].append(status_flags)
        return None, pyaudio.paContinue

    return callback


def print_traceback(label: str) -> None:
    print(f"{label} traceback:")
    traceback.print_exc()


def test_device(label: str, device_index: int) -> dict:
    result = {
        "device": label,
        "index": device_index,
        "opened": False,
        "started": False,
        "stopped": False,
        "closed": False,
        "callbacks": 0,
        "frames": 0,
    }
    pa = None
    stream = None
    stats = {"callbacks": 0, "frames": 0, "status_flags": []}

    print(f"\n=== {label} (device index {device_index}) ===")
    try:
        pa = pyaudio.PyAudio()
        stream = pa.open(
            format=SAMPLE_FORMAT,
            channels=CHANNELS,
            rate=SAMPLE_RATE,
            input=True,
            input_device_index=device_index,
            frames_per_buffer=FRAMES_PER_BUFFER,
            stream_callback=make_discard_callback(stats),
            start=False,
        )
        result["opened"] = True
        print("Açılma: BAŞARILI")

        try:
            stream.start_stream()
            result["started"] = True
            print("Başlatma: BAŞARILI")
        except Exception:
            print("Başlatma: BAŞARISIZ")
            print_traceback("start_stream")

        if result["started"]:
            try:
                time.sleep(TEST_SECONDS)
                active = stream.is_active()
                result["callbacks"] = stats["callbacks"]
                result["frames"] = stats["frames"]
                if not active:
                    raise RuntimeError(
                        "Akış 3 saniyelik deneme sonunda etkin değildi."
                    )
                if stats["callbacks"] == 0:
                    raise RuntimeError(
                        "Akış başladı ancak callback'e ses bloğu ulaşmadı."
                    )
                print(
                    f"Çalışma: BAŞARILI ({TEST_SECONDS} saniye; "
                    f"{stats['callbacks']} callback; {stats['frames']} frame)"
                )
                if stats["status_flags"]:
                    print(
                        "PortAudio status_flags: "
                        f"{stats['status_flags']}"
                    )
            except Exception:
                print("Çalışma: BAŞARISIZ")
                print_traceback("3 saniyelik akış testi")

    except Exception:
        print("Açılma: BAŞARISIZ" if not result["opened"] else "Test: BAŞARISIZ")
        print_traceback("PyAudio/stream açma")

    finally:
        if stream is not None:
            try:
                if stream.is_active():
                    stream.stop_stream()
                    result["stopped"] = True
                    print("Durdurma: BAŞARILI")
                elif result["started"]:
                    result["stopped"] = True
                    print("Durdurma: Akış zaten pasifti")
                else:
                    print("Durdurma: Başlatılmadığı için gerekmedi")
            except Exception:
                print("Durdurma: BAŞARISIZ")
                print_traceback("stop_stream")

            try:
                stream.close()
                result["closed"] = True
                print("Kapatma: BAŞARILI")
            except Exception:
                print("Kapatma: BAŞARISIZ")
                print_traceback("stream.close")

        if pa is not None:
            try:
                pa.terminate()
            except Exception:
                print("PyAudio yöneticisi kapatılırken hata:")
                print_traceback("terminate")

    return result


def main() -> None:
    print(
        "Bu tanılama mikrofondan ve sistem sesinden 3'er saniye veri alıp "
        "hemen atar; diske ses yazmaz."
    )
    confirmation = input(
        "Gerçek toplantıda olmadığınızı ve kontrollü test yaptığınızı "
        "onaylamak için EVET yazın: "
    )
    if confirmation.strip().casefold() != "evet":
        print("Onay verilmedi; hiçbir ses akışı açılmadı.")
        return

    results = []
    for label, device_index in DEVICES:
        # A device failure is reported with its traceback; the next is still tested.
        results.append(test_device(label, device_index))

    print("\n=== Özet ===")
    for result in results:
        print(
            f"{result['device']} index {result['index']}: "
            f"açıldı={result['opened']}, başlatıldı={result['started']}, "
            f"durduruldu={result['stopped']}, kapatıldı={result['closed']}, "
            f"callback={result['callbacks']}, frame={result['frames']}"
        )


if __name__ == "__main__":
    main()