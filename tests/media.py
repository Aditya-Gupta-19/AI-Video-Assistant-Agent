"""Generates deliberately bad media with ffmpeg's synthetic sources, so no real recordings are needed.
A sine tone stands in for speech: the F1 stages only care about level, channels, tracks and length."""
import subprocess
from pathlib import Path

TONE = "sine=frequency=440:sample_rate={rate}:duration={secs}"


def ff(*args: str) -> None:
    subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", *args], check=True)


def tone(path: Path, secs: float = 8, rate: int = 16000, af: str = "volume=0.5") -> Path:
    ff("-f", "lavfi", "-i", TONE.format(rate=rate, secs=secs), "-af", af, str(path))
    return path


def stereo_cancelling(path: Path) -> Path:  # right = -left, so (L+R)/2 is silence
    return tone(path, af="volume=0.5,pan=stereo|c0=c0|c1=-1*c0")


def stereo_one_side_silent(path: Path) -> Path:
    return tone(path, af="volume=0.5,pan=stereo|c0=0*c0|c1=c0")


def surround_centre_only(path: Path) -> Path:  # dialogue only on FC of a 5.1 layout
    return tone(path, af="volume=0.5,pan=5.1|c2=c0")


def narrowband(path: Path) -> Path:
    return tone(path, rate=8000)


def silent(path: Path, secs: float = 8) -> Path:
    ff("-f", "lavfi", "-i", f"anullsrc=r=16000:cl=mono:d={secs}", str(path))
    return path


def video_without_audio(path: Path) -> Path:
    ff("-f", "lavfi", "-i", "color=c=black:s=64x64:d=3", "-c:v", "mpeg4", str(path))
    return path


def two_tracks_spanish_silent_english_tone(path: Path) -> Path:
    ff("-f", "lavfi", "-i", "anullsrc=r=16000:cl=mono:d=8", "-f", "lavfi", "-i", TONE.format(rate=16000, secs=8),
       "-map", "0", "-map", "1", "-metadata:s:a:0", "language=spa", "-metadata:s:a:1", "language=eng", str(path))
    return path


def truncated(path: Path, keep: float = 0.5) -> Path:  # mp3 keeps its declared length in the header
    full = tone(path, secs=60).read_bytes()
    path.write_bytes(full[: int(len(full) * keep)])
    return path


def not_media(path: Path) -> Path:
    path.write_text("this is just text, not a video")
    return path


def gapped_tone(path: Path, secs: int = 1500, period: int = 100, gap_from: int = 96) -> Path:
    """Tone with a 4 s silence at the end of every `period` seconds: natural places to cut."""
    return tone(path, secs=secs, af=f"volume=0:enable='gte(mod(t,{period}),{gap_from})'")


def speech(path: Path, text: str) -> Path:
    """Real synthetic speech via Windows' built-in TTS (Windows only)."""
    script = ("Add-Type -AssemblyName System.Speech;$t=New-Object System.Speech.Synthesis.SpeechSynthesizer;"
              f"$t.SetOutputToWaveFile('{path}');$t.Speak('{text}');$t.Dispose()")
    subprocess.run(["powershell", "-NoProfile", "-Command", script], check=True)
    return path
