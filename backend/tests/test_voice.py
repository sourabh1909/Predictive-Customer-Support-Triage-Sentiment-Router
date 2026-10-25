"""Voice complaints: upload checks, decoding, silence, transcription success/failure, auth, and the
hand-off into the one existing ticket pipeline (with retry-safe creation). Whisper is faked here;
the real model is exercised by one test only when it has been downloaded."""
import io
import math
import struct
import time
import uuid
import wave
from pathlib import Path

import numpy as np
import pytest

from app.config import settings
from app.db import SessionLocal
from app.models import Ticket
from app.services import speech


def wav_bytes(seconds=1.5, freq=440.0, amplitude=0.3, rate=16000) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        n = int(seconds * rate)
        w.writeframes(b"".join(struct.pack("<h", int(amplitude * 32767 * math.sin(2 * math.pi * freq * i / rate)))
                               for i in range(n)))
    return buf.getvalue()


def webm_bytes(seconds=1.5) -> bytes:
    """What Chrome's MediaRecorder produces: WebM with Opus audio."""
    import av
    out = io.BytesIO()
    with av.open(out, mode="w", format="webm") as c:
        s = c.add_stream("libopus", rate=48000)
        s.layout = "mono"
        t = np.arange(int(seconds * 48000)) / 48000
        samples = (0.3 * np.sin(2 * np.pi * 440 * t)).astype(np.float32).reshape(1, -1)
        frame = av.AudioFrame.from_ndarray(samples, format="flt", layout="mono")
        frame.sample_rate = 48000
        for p in s.encode(frame):
            c.mux(p)
        for p in s.encode(None):
            c.mux(p)
    return out.getvalue()


class FakeEngine(speech.WhisperEngine):
    def __init__(self, text="Our production dashboard is down for all users, please fix it ASAP", delay=0.0, error=None):
        super().__init__(backend=self._run)
        self.text, self.delay, self.err, self.calls = text, delay, error, 0
        self.name = "fake-whisper"

    def _run(self, audio):
        self.calls += 1
        if self.delay:
            time.sleep(self.delay)
        if self.err:
            raise self.err
        return self.text


@pytest.fixture
def fake(monkeypatch):
    e = FakeEngine()
    speech.set_engine(e)
    monkeypatch.setattr(settings, "voice_enabled", True)
    yield e
    speech.set_engine(None)


def upload(c, data, name="voice.webm", mime="audio/webm;codecs=opus"):
    return c.post("/api/voice/transcribe", files={"audio": (name, data, mime)})


# ---------------------------------------------------------------- uploads and decoding
def test_browser_webm_is_transcribed(login, fake):
    res = upload(login("priya"), webm_bytes())
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["transcript"].startswith("Our production dashboard") and body["model"] == "fake-whisper"
    assert 1.2 <= body["duration_seconds"] <= 1.7 and body["language"] == "en"


def test_wav_upload_and_decoding(login, fake):
    assert upload(login("priya"), wav_bytes(), "clip.wav", "audio/wav").status_code == 200
    audio = speech.decode(wav_bytes(seconds=2.0, rate=44100))
    assert audio.dtype == np.float32 and abs(audio.size / speech.SAMPLE_RATE - 2.0) < 0.05   # resampled to 16 kHz


def test_invalid_files_are_refused(login, fake, monkeypatch):
    c = login("priya")
    assert upload(c, b"just some text", "notes.txt", "text/plain").status_code == 415           # wrong type
    assert upload(c, b"hello, not really audio", "fake.webm", "audio/webm").status_code == 415  # magic bytes
    assert upload(c, b"", "empty.webm", "audio/webm").status_code == 422
    assert upload(c, b"\x1a\x45\xdf\xa3" + b"\x00" * 200, "broken.webm", "audio/webm").status_code == 422   # corrupt
    monkeypatch.setattr(settings, "voice_max_upload_mb", 1)
    big = upload(c, b"RIFF" + b"\x00\x00\x00\x00WAVE" + b"\x00" * (1024 * 1024 + 10), "big.wav", "audio/wav")
    assert big.status_code == 413
    assert fake.calls == 0                       # the model never ran on bad input


def test_silent_short_and_long_recordings(login, fake, monkeypatch):
    c = login("priya")
    silent = upload(c, wav_bytes(amplitude=0.0), "silence.wav", "audio/wav")
    assert silent.status_code == 422 and "couldn't hear" in silent.json()["detail"]
    assert upload(c, wav_bytes(seconds=0.2), "short.wav", "audio/wav").status_code == 422
    monkeypatch.setattr(settings, "voice_max_seconds", 2)
    long = upload(c, wav_bytes(seconds=4.0), "long.wav", "audio/wav")
    assert long.status_code == 422 and "longer than 2 seconds" in long.json()["detail"]
    assert fake.calls == 0


# ---------------------------------------------------------------- transcription outcomes
def test_no_words_failure_timeout_and_missing_model(login, fake, monkeypatch):
    c = login("priya")
    fake.text = "   "
    assert upload(c, wav_bytes(), "a.wav", "audio/wav").status_code == 422
    fake.text, fake.err = "x", RuntimeError("model crashed")
    failed = upload(c, wav_bytes(), "a.wav", "audio/wav")
    assert failed.status_code == 503 and "type your complaint" in failed.json()["detail"]
    fake.err, fake.delay = None, 1.0
    monkeypatch.setattr(settings, "voice_timeout_seconds", 0.1)
    assert upload(c, wav_bytes(), "a.wav", "audio/wav").status_code == 504
    speech.set_engine(speech.WhisperEngine())                      # real engine, no model configured
    monkeypatch.setattr(settings, "voice_model_path", "")
    missing = upload(c, wav_bytes(), "a.wav", "audio/wav")
    assert missing.status_code == 503 and "type your complaint" in missing.json()["detail"]
    monkeypatch.setattr(settings, "voice_enabled", False)
    assert upload(c, wav_bytes(), "a.wav", "audio/wav").status_code == 503


def test_status_reports_availability(login, monkeypatch, tmp_path):
    c = login("priya")
    monkeypatch.setattr(settings, "voice_model_path", "")
    assert c.get("/api/voice/status").json()["available"] is False
    (tmp_path / "config.json").write_text("{}")
    monkeypatch.setattr(settings, "voice_model_path", str(tmp_path))
    s = c.get("/api/voice/status").json()
    assert s["available"] is True and s["max_seconds"] == settings.voice_max_seconds


# ---------------------------------------------------------------- access
def test_only_customers_and_admins_can_transcribe(login, anon, fake):
    assert anon.post("/api/voice/transcribe", files={"audio": ("a.wav", wav_bytes(), "audio/wav")}).status_code == 401
    for agent in ("level1", "level2", "level3"):
        assert upload(login(agent), wav_bytes(), "a.wav", "audio/wav").status_code == 403
    assert upload(login("admin"), wav_bytes(), "a.wav", "audio/wav").status_code == 200


def test_rate_limit(login, fake, monkeypatch):
    monkeypatch.setattr(settings, "voice_per_hour", 2)
    c = login("elena")
    codes = [upload(c, wav_bytes(), "a.wav", "audio/wav").status_code for _ in range(3)]
    assert codes == [200, 200, 429]


# ---------------------------------------------------------------- into the existing ticket pipeline
def test_edited_transcript_becomes_a_normal_ticket(login, fake):
    priya = login("priya")
    heard = upload(priya, webm_bytes()).json()["transcript"]
    edited = heard + " Since 9 am, all 40 users are blocked."              # the customer edits before sending
    res = priya.post("/api/tickets", json={"category": "outage", "body": edited, "channel": "voice",
                                           "client_request_id": uuid.uuid4().hex})
    assert res.status_code == 201, res.text
    t = res.json()
    assert t["channel"] == "voice" and t["body"] == edited
    assert t["route"] == "level3" and "Expert Escalation" in t["level_name"]          # outage -> experts
    assert t["priority_band"] == "urgent" and t["tone"] in ("upset", "concerned", "calm")
    assert "priority" not in t and "analysis" not in t                              # still no numeric scores
    with SessionLocal() as db:
        row = db.get(Ticket, t["id"])
        assert row.channel == "voice" and "outage" in row.critical_flags and row.priority > 0


def test_retried_submit_creates_one_ticket(login, fake):
    priya = login("priya")
    key = uuid.uuid4().hex
    body = {"category": "billing", "body": "I was charged twice for the Tranemo plan this month, please refund.",
            "channel": "voice", "client_request_id": key}
    first, second = priya.post("/api/tickets", json=body), priya.post("/api/tickets", json=body)
    assert (first.status_code, second.status_code) == (201, 200) and first.json()["id"] == second.json()["id"]
    with SessionLocal() as db:
        assert db.query(Ticket).filter(Ticket.client_request_id == key).count() == 1


def test_transcribing_never_creates_a_ticket(login, fake):
    with SessionLocal() as db:
        before = db.query(Ticket).count()
    c = login("priya")
    for _ in range(3):
        assert upload(c, webm_bytes()).status_code == 200
    with SessionLocal() as db:
        assert db.query(Ticket).count() == before


def test_typed_tickets_unchanged(login):
    t = login("priya").post("/api/tickets", json={"category": "howto", "body": "How do I export the Vetlanda report?"}).json()
    assert t["channel"] == "web" and t["id"]


REAL = Path(__file__).resolve().parents[1] / "models" / "whisper-base"


@pytest.mark.skipif(not (REAL / "model.safetensors").exists(), reason="Whisper model not downloaded")
def test_real_whisper_loads_and_runs(monkeypatch):
    monkeypatch.setattr(settings, "voice_model_path", str(REAL))
    e = speech.WhisperEngine()
    out = e.transcribe(np.zeros(speech.SAMPLE_RATE, dtype=np.float32) + 0.0, timeout=120)
    assert isinstance(out, str) and e.name == "whisper-base"
