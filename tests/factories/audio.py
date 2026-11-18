"""Deterministic tiny audio files generated without external encoders."""

from __future__ import annotations

import struct
import wave
from pathlib import Path


def write_wav(path: Path, *, frames: int = 8000, framerate: int = 8000, sample_width: int = 2) -> Path:
    """Write a silent mono PCM WAV file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(sample_width)
        handle.setframerate(framerate)
        handle.writeframes(b"\x00" * sample_width * frames)
    return path


def flac_bytes(*, comments: tuple[str, ...] = (), total_samples: int = 88200) -> bytes:
    """Build a minimal valid FLAC stream with an optional Vorbis comment block."""
    streaminfo = bytearray()
    streaminfo += struct.pack(">HH", 4096, 4096)
    streaminfo += b"\x00\x00\x00"
    streaminfo += b"\x00\x00\x00"
    packed = (44100 << 44) | ((1 - 1) << 41) | ((16 - 1) << 36) | total_samples
    streaminfo += packed.to_bytes(8, "big")
    streaminfo += b"\x00" * 16
    assert len(streaminfo) == 34
    blocks = bytes([0x80 if not comments else 0x00]) + len(streaminfo).to_bytes(3, "big") + bytes(streaminfo)
    if comments:
        vendor = b"syncope-tests"
        body = struct.pack("<I", len(vendor)) + vendor + struct.pack("<I", len(comments))
        for item in comments:
            encoded = item.encode("utf-8")
            body += struct.pack("<I", len(encoded)) + encoded
        blocks += bytes([0x84]) + len(body).to_bytes(3, "big") + body
    return b"fLaC" + blocks


def write_flac(path: Path, *, comments: tuple[str, ...] = (), total_samples: int = 88200) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(flac_bytes(comments=comments, total_samples=total_samples))
    return path


def mp3_bytes(*, frames: int = 10) -> bytes:
    """Build MPEG-1 Layer III 128 kbps 44.1 kHz silent frames."""
    header = bytes([0xFF, 0xFB, 0x90, 0x00])
    frame = header + b"\x00" * (417 - 4)
    return frame * frames


def write_mp3(path: Path, *, frames: int = 10) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(mp3_bytes(frames=frames))
    return path
