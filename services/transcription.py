"""Gemini Live olaylarını kaynaklı ara ve nihai transkript kayıtlarına çevirir.

Bu katman ses aygıtı, Qt ve kalıcı depolama bilmez. Olay zaman damgası API
yanıtının alındığı anı temsil eder; konuşma başlangıcını tahmin etmez.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from google.genai import types


@dataclass
class LiveTranscriptCollector:
    source: str
    last_interim_text: str = ""
    final_count: int = 0
    interim_count: int = 0
    token_usage: dict[str, int] = field(default_factory=dict)

    def consume(
        self,
        response: Any,
        *,
        received_at_monotonic: float,
        meeting_origin_monotonic: float,
    ) -> dict[str, Any]:
        usage_result: dict[str, int] = {}
        usage = getattr(response, "usage_metadata", None)
        if usage is not None:
            for key, attr in (
                ("input", "prompt_token_count"),
                ("output", "candidates_token_count"),
                ("total", "total_token_count"),
            ):
                value = getattr(usage, attr, None)
                if value is not None:
                    usage_result[key] = int(value)
                    self.token_usage[key] = max(self.token_usage.get(key, 0), int(value))

        content = getattr(response, "server_content", None)
        if content is None:
            return {"events": [], "turn_complete": False, "token_usage": usage_result}

        interaction_status = getattr(content, "interaction_status", None)
        idle_status = getattr(getattr(types, "InteractionStatus", object), "IDLE", None)
        turn_complete = bool(getattr(content, "turn_complete", False)) or (
            idle_status is not None and interaction_status == idle_status
        )
        elapsed = max(0.0, received_at_monotonic - meeting_origin_monotonic)
        events: list[dict[str, Any]] = []

        interim_obj = getattr(content, "interim_input_transcription", None)
        interim_text = getattr(interim_obj, "text", None) if interim_obj else None
        if isinstance(interim_text, str) and interim_text.strip():
            text = interim_text.strip()
            if text != self.last_interim_text:
                self.last_interim_text = text
                self.interim_count += 1
                events.append({
                    "kind": "interim",
                    "source": self.source,
                    "timestamp_seconds": elapsed,
                    "text": text,
                    "is_final": False,
                })

        final_obj = getattr(content, "input_transcription", None)
        final_text = getattr(final_obj, "text", None) if final_obj else None
        if isinstance(final_text, str) and final_text.strip():
            self.final_count += 1
            events.append({
                "kind": "final",
                "segment_id": f"{self.source.casefold()}-{self.final_count:06d}",
                "source": self.source,
                "timestamp_seconds": elapsed,
                "timestamp_semantics": "API yanıtının alındığı zaman; konuşma başlangıcı değildir.",
                "text": final_text.strip(),
                "is_final": True,
            })
            self.last_interim_text = ""

        return {
            "events": events,
            "turn_complete": turn_complete,
            "interaction_status": str(interaction_status) if interaction_status is not None else None,
            "token_usage": usage_result,
        }

