"""Load a short local recording into clean PCM WAV bytes, in memory only, for native model listening.

Plain PCM WAV is parsed with the stdlib and re-written with a bare header (metadata chunks dropped).
Other sniffed containers go through ffmpeg with the demuxer forced from the magic bytes and only the
``file``/``pipe`` protocol allowed, reading our in-memory copy (a Linux memfd when available, else
stdin): ffmpeg never opens the model-supplied path, a playlist or the network.
"""

from __future__ import annotations

import io
import os
import stat
import subprocess
import wave
from dataclasses import dataclass

from tools.audio_container import sniff_container

MAX_SOURCE_BYTES = 20 * 1024 * 1024
MAX_WAV_BYTES = 12 * 1024 * 1024
MAX_SECONDS = 60
_TRANSCODE_TIMEOUT_S = 30
_TRANSCODE_RATE = 24000
# Sniffed container -> ffmpeg demuxer, forced so ffmpeg never probes formats that open other inputs.
_DEMUXERS = {"mp3": "mp3", "ogg": "ogg", "flac": "flac", "aac": "aac", "m4a": "mov", "mp4": "mov",
             "webm": "matroska"}
_SUPPORTED = "WAV, MP3, OGG/Opus, FLAC, M4A/AAC or WebM"


class ClipError(ValueError):
    """A user-facing reason the recording cannot be sent."""


@dataclass(frozen=True)
class Clip:
    wav: bytes
    seconds: float
    source_format: str


def load_clip(raw_path: str) -> Clip:
    """Validate ``raw_path`` (local, absolute, read guard, regular file, size) and decode it."""
    path = _checked_path(raw_path)
    data = _read_bounded(path)
    container = sniff_container(data)
    if container is None:
        raise ClipError(f"Unsupported audio format for {os.path.basename(path)}; use {_SUPPORTED}.")
    label = os.path.basename(path)
    if container == "wav":
        try:
            return _pcm_wav(data, "wav", label)
        except (wave.Error, EOFError):
            pass  # compressed/float/odd-layout WAV: let ffmpeg normalise it
    try:
        return _pcm_wav(_transcode(data, container, label), container, label, transcoded=True)
    except (wave.Error, EOFError):
        raise ClipError(f"Could not decode {label} as audio.") from None


def _checked_path(raw_path: str) -> str:
    text = raw_path.strip() if isinstance(raw_path, str) else ""
    if not text:
        raise ClipError("listen_audio needs the path of a local audio file.")
    if "://" in text or text.lower().startswith(("data:", "file:")):
        raise ClipError("listen_audio reads local files only, not URLs.")
    from tools.image_source import _is_local_terminal_backend

    if not _is_local_terminal_backend():
        raise ClipError("listen_audio reads local files only; this session's terminal backend is remote.")
    path = os.path.expanduser(text)
    if not os.path.isabs(path):
        raise ClipError("Give listen_audio an absolute path to the audio file.")
    from agent.file_safety import get_read_block_error

    if blocked := get_read_block_error(path):
        raise ClipError(blocked)
    return path


def _read_bounded(path: str) -> bytes:
    flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_CLOEXEC", 0)
    try:
        fd = os.open(path, flags)  # O_NONBLOCK: a FIFO opens at once and is refused below
    except FileNotFoundError:
        raise ClipError(f"Audio file not found: {path}") from None
    except IsADirectoryError:
        raise ClipError(f"{path} is not a regular file.") from None
    except OSError as exc:
        raise ClipError(f"Could not open {path}: {exc.strerror or exc}") from None
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        raise ClipError(f"{path} is not a regular file.")
    with os.fdopen(fd, "rb") as handle:
        data = handle.read(MAX_SOURCE_BYTES + 1)
    if len(data) > MAX_SOURCE_BYTES:
        raise ClipError(f"{path} is larger than {MAX_SOURCE_BYTES // (1024 * 1024)} MB; trim it first.")
    if not data:
        raise ClipError(f"{path} is empty.")
    return data


def _pcm_wav(data: bytes, source_format: str, label: str, *, transcoded: bool = False) -> Clip:
    """Parse PCM WAV, enforce the duration and payload caps, and re-write a bare header."""
    with wave.open(io.BytesIO(data), "rb") as reader:
        channels, width, rate = reader.getnchannels(), reader.getsampwidth(), reader.getframerate()
        if not (1 <= channels <= 2 and 1 <= width <= 4 and 8000 <= rate <= 96000):
            raise wave.Error("unusual layout")
        # Header frame counts can be bogus (streamed WAV); read at most one frame past the cap.
        frames = reader.readframes(min(reader.getnframes(), MAX_SECONDS * rate + 1))
    count = len(frames) // (channels * width)
    if count == 0:
        raise ClipError("The recording contains no audio samples.")
    seconds = count / rate
    if seconds > MAX_SECONDS:
        raise ClipError(f"The recording is longer than {MAX_SECONDS} seconds; send a shorter clip.")
    out = io.BytesIO()
    with wave.open(out, "wb") as writer:
        writer.setnchannels(channels)
        writer.setsampwidth(width)
        writer.setframerate(rate)
        writer.writeframes(frames[: count * channels * width])
    wav = out.getvalue()
    if len(wav) > MAX_WAV_BYTES:
        if transcoded:
            raise ClipError("The decoded recording is too large to send.")
        return _pcm_wav(_transcode(data, "wav", label), "wav", label, transcoded=True)
    return Clip(wav=wav, seconds=round(seconds, 2), source_format=source_format)


def _transcode(data: bytes, container: str, label: str) -> bytes:
    from tools.transcription_audio import _find_ffmpeg_binary

    ffmpeg = _find_ffmpeg_binary()
    if not ffmpeg:
        raise ClipError(f"Converting {label} needs ffmpeg, which is not installed; send a plain PCM WAV audio file.")
    demuxer = _DEMUXERS.get(container, container)
    memfd = _memfd_with(data)
    source, protocols = (f"file:/proc/self/fd/{memfd}", "file") if memfd is not None else ("pipe:0", "pipe")
    command = [
        ffmpeg, "-hide_banner", "-loglevel", "error", "-protocol_whitelist", protocols, "-f", demuxer,
        "-i", source, "-map", "0:a:0", "-t", str(MAX_SECONDS + 1), "-ac", "1", "-ar", str(_TRANSCODE_RATE),
        "-c:a", "pcm_s16le", "-f", "wav", "pipe:1",
    ]
    try:
        done = subprocess.run(
            command, input=None if memfd is not None else data,
            stdin=subprocess.DEVNULL if memfd is not None else None, capture_output=True,
            timeout=_TRANSCODE_TIMEOUT_S, pass_fds=(memfd,) if memfd is not None else (), check=False,
        )
    except subprocess.TimeoutExpired:
        raise ClipError(f"Decoding {label} timed out.") from None
    finally:
        if memfd is not None:
            os.close(memfd)
    if done.returncode != 0 or not done.stdout:
        raise ClipError(f"Could not decode {label} as {container} audio.")
    return done.stdout


def _memfd_with(data: bytes):
    """A seekable in-memory fd holding ``data`` (MP4/M4A need seeking), or None off Linux."""
    if not (hasattr(os, "memfd_create") and os.path.isdir("/proc/self/fd")):
        return None
    fd = os.memfd_create("listen_audio")  # CLOEXEC: only the ffmpeg child gets it, via pass_fds
    view = memoryview(data)
    while view:
        view = view[os.write(fd, view):]
    os.lseek(fd, 0, os.SEEK_SET)
    return fd
