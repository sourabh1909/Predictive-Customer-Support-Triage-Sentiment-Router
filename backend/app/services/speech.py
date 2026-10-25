"""Speech-to-text for voice complaints, with a local Whisper model (no audio leaves the server).

- The model loads once, lazily, behind a lock, from VOICE_MODEL_PATH (configuration only, never
  from a request) and is reused. One transcription at a time, in a worker thread, with a deadline.
- Uploads are checked by size, declared type and magic bytes, then decoded IN MEMORY with PyAV
  (bundled FFmpeg decoders): browser recordings (WebM/Opus, Ogg, MP4/AAC), WAV, MP3 and FLAC.
  No temporary files are written, so nothing can be left behind.
- Empty, silent, too short, too long or corrupt audio is refused with a clear reason before the
  model runs (Whisper tends to "hear" words in silence).
- Transcription never creates a ticket: the customer reviews the text and submits it through the
  normal ticket API, so retrying a transcription can't create duplicates.
"""
from __future__ import annotations

import io
import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout
from dataclasses import dataclass
from pathlib import Path

import numpy as np

from app.config import settings

log = logging.getLogger("triage.voice")
SAMPLE_RATE = 16_000
SILENCE_RMS = 0.003          # about -50 dBFS: below this the recording is treated as silent

# Declared MIME family -> accepted, and the magic bytes we expect for each container.
ACCEPTED_TYPES = {"audio/webm", "video/webm", "audio/ogg", "audio/wav", "audio/x-wav", "audio/wave", "audio/vnd.wave",
                  "audio/mp4", "audio/x-m4a", "audio/aac", "audio/mpeg", "audio/mp3", "audio/flac", "audio/x-flac"}


class VoiceError(Exception):
    """A problem with the audio or the model, with an HTTP status and a message for the customer."""

    def __init__(self, code: str, status: int, message: str) -> None:
        super().__init__(message)
        self.code, self.status, self.message = code, status, message


@dataclass
class Transcript:
    text: str
    duration_seconds: float
    model: str
    processing_ms: int


def container_of(head: bytes) -> str | None:
    if head.startswith(b"\x1a\x45\xdf\xa3"):
        return "webm"
    if head.startswith(b"OggS"):
        return "ogg"
    if head.startswith(b"RIFF") and head[8:12] == b"WAVE":
        return "wav"
    if head[4:8] == b"ftyp":
        return "mp4"
    if head.startswith(b"fLaC"):
        return "flac"
    if head.startswith(b"ID3") or (len(head) > 1 and head[0] == 0xFF and head[1] & 0xE0 == 0xE0):
        return "mp3"
    return None


def validate(data: bytes, content_type: str | None) -> str:
    if not data:
        raise VoiceError("empty", 422, "The recording is empty. Please record again.")
    if len(data) > settings.voice_max_upload_mb * 1024 * 1024:
        raise VoiceError("too_large", 413, f"The recording is larger than {settings.voice_max_upload_mb} MB.")
    base = (content_type or "").split(";")[0].strip().lower()
    if base not in ACCEPTED_TYPES:
        raise VoiceError("unsupported_type", 415, "Unsupported audio format. Please record in the browser or upload WebM, Ogg, MP4, WAV, MP3 or FLAC.")
    kind = container_of(data[:16])
    if kind is None:
        raise VoiceError("unsupported_type", 415, "That file doesn't look like audio.")
    return kind


def decode(data: bytes) -> np.ndarray:
    """Any supported container -> mono float32 at 16 kHz. Stops early if the audio is too long."""
    import av

    limit = int((settings.voice_max_seconds + 1) * SAMPLE_RATE)
    chunks, total = [], 0
    try:
        with av.open(io.BytesIO(data), mode="r") as container:
            stream = next((s for s in container.streams if s.type == "audio"), None)
            if stream is None:
                raise VoiceError("no_audio", 422, "The file has no audio track.")
            resampler = av.AudioResampler(format="flt", layout="mono", rate=SAMPLE_RATE)
            for frame in container.decode(stream):
                for out in resampler.resample(frame):
                    arr = out.to_ndarray().reshape(-1)
                    chunks.append(arr)
                    total += arr.size
                if total > limit:
                    raise VoiceError("too_long", 422, f"The recording is longer than {settings.voice_max_seconds} seconds. Please keep it shorter.")
            for out in resampler.resample(None):          # flush
                chunks.append(out.to_ndarray().reshape(-1))
    except VoiceError:
        raise
    except Exception as exc:    # corrupt or truncated files
        raise VoiceError("corrupt", 422, "We couldn't read that recording. Please record again.") from exc
    return np.concatenate(chunks).astype(np.float32) if chunks else np.zeros(0, dtype=np.float32)


def check_audio(audio: np.ndarray) -> float:
    seconds = audio.size / SAMPLE_RATE
    if seconds < settings.voice_min_seconds:
        raise VoiceError("too_short", 422, "The recording is too short. Please say a little more.")
    if seconds > settings.voice_max_seconds + 0.5:
        raise VoiceError("too_long", 422, f"The recording is longer than {settings.voice_max_seconds} seconds.")
    if float(np.sqrt(np.mean(np.square(audio)))) < SILENCE_RMS:
        raise VoiceError("silent", 422, "We couldn't hear anything. Check your microphone and try again.")
    return round(seconds, 1)


# ---------------------------------------------------------------- model
class WhisperEngine:
    """Lazy, thread-safe, single-worker Whisper. `backend` can be injected (tests)."""

    def __init__(self, backend=None) -> None:
        self._backend = backend
        self._load_lock = threading.Lock()
        self._run_lock = threading.Lock()
        self._pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="whisper")
        self.name = "injected" if backend else None
        self.error: str | None = None

    def _load(self):
        path = Path(settings.voice_model_path.strip() or "_missing_")
        if not (path / "config.json").exists():
            raise VoiceError("model_unavailable", 503, "Voice transcription isn't set up on this server. Please type your complaint instead.")
        from transformers import pipeline
        asr = pipeline("automatic-speech-recognition", model=str(path), device=-1)
        self.name = path.name

        def run(audio: np.ndarray) -> str:
            kwargs = {"task": "transcribe"}
            if settings.voice_language:
                kwargs["language"] = settings.voice_language
            out = asr({"raw": audio, "sampling_rate": SAMPLE_RATE}, generate_kwargs=kwargs,
                      chunk_length_s=30 if audio.size > 30 * SAMPLE_RATE else None)
            return out["text"] if isinstance(out, dict) else str(out)
        return run

    def backend(self):
        if self._backend is None:
            with self._load_lock:
                if self._backend is None:
                    try:
                        self._backend = self._load()
                        self.error = None
                    except VoiceError as exc:
                        self.error = exc.code
                        raise
                    except Exception as exc:
                        self.error = "model_load_failed"
                        log.warning("Whisper failed to load: %s", type(exc).__name__)
                        raise VoiceError("model_unavailable", 503, "Voice transcription is unavailable right now. Please type your complaint instead.") from exc
        return self._backend

    def transcribe(self, audio: np.ndarray, timeout: float) -> str:
        def job():
            with self._run_lock:
                return self.backend()(audio)
        try:
            return self._pool.submit(job).result(timeout=timeout)
        except FutureTimeout as exc:
            # A CPU-bound call can't be killed: we stop waiting and the late result is discarded.
            raise VoiceError("timeout", 504, "Transcription took too long. Please try a shorter recording or type your complaint.") from exc
        except VoiceError:
            raise
        except Exception as exc:
            log.warning("Transcription failed: %s", type(exc).__name__)
            raise VoiceError("failed", 503, "Transcription failed. Please try again or type your complaint.") from exc

    def warmup(self) -> None:
        try:
            self.backend()
        except VoiceError:
            pass


_engine: WhisperEngine | None = None
_engine_lock = threading.Lock()


def engine() -> WhisperEngine:
    global _engine
    if _engine is None:
        with _engine_lock:
            if _engine is None:
                _engine = WhisperEngine()
    return _engine


def set_engine(e: WhisperEngine | None) -> None:
    global _engine
    with _engine_lock:
        _engine = e


def status() -> dict:
    """For the page: is voice usable here? (Doesn't load the model.)"""
    path = settings.voice_model_path.strip()
    configured = bool(path) and (Path(path) / "config.json").exists()
    e = _engine
    loaded = e is not None and e._backend is not None
    return {"enabled": settings.voice_enabled, "available": settings.voice_enabled and (configured or loaded),
            "loaded": loaded, "model": (e.name if loaded else Path(path).name if configured else None),
            "max_seconds": settings.voice_max_seconds, "max_upload_mb": settings.voice_max_upload_mb}


def transcribe_bytes(data: bytes, content_type: str | None) -> Transcript:
    """Validate, decode, check and transcribe. Raises VoiceError with a customer-friendly message."""
    if not settings.voice_enabled:
        raise VoiceError("disabled", 503, "Voice complaints are turned off. Please type your complaint instead.")
    start = time.perf_counter()
    validate(data, content_type)
    audio = decode(data)
    seconds = check_audio(audio)
    text = " ".join(engine().transcribe(audio, settings.voice_timeout_seconds).split())
    if not text:
        raise VoiceError("no_speech", 422, "We couldn't make out any words. Please try again, a little closer to the microphone.")
    return Transcript(text=text[:5000], duration_seconds=seconds, model=engine().name or "whisper",
                      processing_ms=int((time.perf_counter() - start) * 1000))
