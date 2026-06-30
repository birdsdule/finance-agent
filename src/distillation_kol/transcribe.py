"""Speech-to-text backends. Azure OpenAI Whisper (default) or local faster-whisper.

RhinoFinance's videos have no captions, so audio must be transcribed. This module
turns an audio file into plain text; the YouTube source downloads the audio and
calls transcribe().
"""

from __future__ import annotations

import logging
from pathlib import Path

from . import config

log = logging.getLogger(__name__)

# Azure OpenAI rejects audio files larger than 25 MB per request.
AZURE_MAX_BYTES = 25 * 1024 * 1024


def transcribe(path: Path) -> str:
    backend = (config.TRANSCRIBE_BACKEND or "none").lower()
    if backend == "azure":
        return transcribe_azure(path)
    if backend == "local":
        return transcribe_local(path)
    log.info("transcription disabled (DKOL_TRANSCRIBE_BACKEND=%s)", backend)
    return ""


# ---- Azure OpenAI Whisper ----
def _azure_client():
    from openai import AzureOpenAI

    if not (config.AZURE_OPENAI_ENDPOINT and config.AZURE_OPENAI_API_KEY):
        raise RuntimeError(
            "Azure backend selected but AZURE_OPENAI_ENDPOINT / AZURE_OPENAI_API_KEY are unset. "
            "See docs/azure-whisper-runbook.md."
        )
    return AzureOpenAI(
        api_key=config.AZURE_OPENAI_API_KEY,
        azure_endpoint=config.AZURE_OPENAI_ENDPOINT,
        api_version=config.AZURE_OPENAI_API_VERSION,
    )


def transcribe_azure(path: Path, client=None) -> str:
    size = path.stat().st_size
    if size > AZURE_MAX_BYTES:
        log.warning(
            "audio %s is %.1f MB > 25 MB Azure limit; skipping (lower DKOL_YT_AUDIO_FORMAT bitrate)",
            path.name, size / 1e6,
        )
        return ""
    client = client or _azure_client()
    with open(path, "rb") as f:
        resp = client.audio.transcriptions.create(
            model=config.AZURE_WHISPER_DEPLOYMENT,
            file=f,
            language=config.WHISPER_LANG,
            response_format="text",
        )
    # response_format="text" returns a bare string; json returns an object with .text
    return resp if isinstance(resp, str) else getattr(resp, "text", "")


# ---- Local faster-whisper ----
def transcribe_local(path: Path) -> str:
    try:
        from faster_whisper import WhisperModel
    except ImportError:
        log.warning("faster-whisper not installed; cannot transcribe locally")
        return ""
    model = WhisperModel(
        config.WHISPER_MODEL,
        device=config.WHISPER_DEVICE,
        compute_type=config.WHISPER_COMPUTE,
    )
    segments, _ = model.transcribe(str(path), language=config.WHISPER_LANG)
    return "\n".join(s.text.strip() for s in segments if s.text.strip())
