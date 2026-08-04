"""Speech-to-text backends. Azure OpenAI Whisper (default) or local faster-whisper.

RhinoFinance's videos have no captions, so audio must be transcribed. This module
turns an audio file into plain text; the YouTube source downloads the audio and
calls transcribe().

Manual imports (screen recordings, full-video downloads) can be large video
containers well over Azure's 25 MB/request limit. `shrink_audio_for_whisper`
extracts + downsamples such files to a small mono MP3 via ffmpeg so any recorded
file "just works" instead of being skipped.
"""

from __future__ import annotations

import logging
import subprocess
import tempfile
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


# ---- ffmpeg-based shrink (for oversized recordings / video containers) ----
def _ffmpeg_exe() -> str | None:
    """Locate an ffmpeg binary: prefer the pip-provided static one, else PATH."""
    try:
        import imageio_ffmpeg

        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:  # noqa: BLE001 - fall back to a system ffmpeg if present
        from shutil import which

        return which("ffmpeg")


def shrink_audio_for_whisper(path: Path, target_bytes: int = AZURE_MAX_BYTES) -> Path:
    """Return a Whisper-friendly path: original if already small, else a compact
    mono 16 kHz MP3 extracted via ffmpeg. Returns the original on any failure.

    16 kHz mono @ 32 kbps keeps ~100 min of speech under 25 MB and is plenty for ASR.
    """
    exe = _ffmpeg_exe()
    if not exe:
        log.warning("ffmpeg not available; cannot shrink %s (install extras: pip install -e .[ingest])",
                    path.name)
        return path
    out = Path(tempfile.gettempdir()) / f"{path.stem}.whisper.mp3"
    cmd = [exe, "-y", "-i", str(path), "-vn", "-ac", "1", "-ar", "16000", "-b:a", "32k", str(out)]
    try:
        subprocess.run(cmd, check=True, capture_output=True, timeout=1800)
    except Exception as e:  # noqa: BLE001 - transcode failure is non-fatal
        log.warning("ffmpeg shrink failed for %s: %s", path.name, e)
        return path
    if out.exists() and out.stat().st_size > 0:
        log.info("shrank %s (%.1f MB) -> %s (%.1f MB) for Whisper",
                 path.name, path.stat().st_size / 1e6, out.name, out.stat().st_size / 1e6)
        return out
    return path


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
    tmp: Path | None = None
    if path.stat().st_size > AZURE_MAX_BYTES:
        shrunk = shrink_audio_for_whisper(path)
        if shrunk != path:
            tmp = shrunk
            path = shrunk
    try:
        size = path.stat().st_size
        if size > AZURE_MAX_BYTES:
            log.warning(
                "audio %s is %.1f MB > 25 MB Azure limit even after shrink; skipping "
                "(split the recording into shorter parts)",
                path.name, size / 1e6,
            )
            return ""
        client = client or _azure_client()
        # Azure detects the audio format from the multipart filename; a non-ASCII or
        # odd name (e.g. a Chinese video title) makes it reject a valid file. Always
        # send a clean ASCII name carrying the real extension.
        send_name = f"audio{path.suffix.lower() or '.mp3'}"
        with open(path, "rb") as f:
            resp = client.audio.transcriptions.create(
                model=config.AZURE_WHISPER_DEPLOYMENT,
                file=(send_name, f.read()),
                language=config.WHISPER_LANG,
                response_format="text",
            )
        # response_format="text" returns a bare string; json returns an object with .text
        return resp if isinstance(resp, str) else getattr(resp, "text", "")
    finally:
        if tmp is not None:
            tmp.unlink(missing_ok=True)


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
