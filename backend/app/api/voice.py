"""Voice complaints: transcription only. The confirmed text is submitted through POST /api/tickets
(channel "voice"), so there is exactly one ticket pipeline and a transcription retry can never
create a ticket."""
import asyncio

from fastapi import APIRouter, Depends, File, HTTPException, Request, UploadFile
from pydantic import BaseModel

from app.auth import check_rate_limit, require
from app.config import settings
from app.models import User
from app.nlp.rules import detect_language
from app.services import speech

router = APIRouter(prefix="/api/voice", tags=["voice"])
can_use_voice = require("customer", "admin")


class TranscriptOut(BaseModel):
    transcript: str
    language: str            # en | hi-en | hi (same detector the triage pipeline uses)
    duration_seconds: float
    model: str
    processing_ms: int


@router.get("/status")
def voice_status(_: User = Depends(can_use_voice)) -> dict:
    return speech.status()


@router.post("/transcribe", response_model=TranscriptOut)
async def transcribe(request: Request, audio: UploadFile = File(...), user: User = Depends(can_use_voice)) -> TranscriptOut:
    """Turn a recording into text for the customer to review. Creates nothing; stores nothing."""
    limit = settings.voice_max_upload_mb * 1024 * 1024
    length = request.headers.get("content-length")
    if length and length.isdigit() and int(length) > limit + 64 * 1024:
        raise HTTPException(413, f"The recording is larger than {settings.voice_max_upload_mb} MB.")
    check_rate_limit(f"voice:{user.id}", limit=settings.voice_per_hour, window_sec=3600)
    data = await audio.read(limit + 1)
    try:
        # Decoding and inference are CPU-bound: run them off the event loop.
        result = await asyncio.to_thread(speech.transcribe_bytes, data, audio.content_type)
    except speech.VoiceError as exc:
        raise HTTPException(exc.status, exc.message) from None
    finally:
        del data          # the recording is never stored
    return TranscriptOut(transcript=result.text, language=detect_language(result.text),
                         duration_seconds=result.duration_seconds, model=result.model, processing_ms=result.processing_ms)
