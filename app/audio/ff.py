"""Thin wrappers over ffprobe/ffmpeg. Argument lists only (never a shell string) and
`-protocol_whitelist file` so a crafted playlist inside a media file cannot make ffmpeg fetch URLs."""
import json
import re
import subprocess
from pathlib import Path

from app.errors import ErrorCode, PipelineError

SAFE = ["-hide_banner", "-nostdin", "-protocol_whitelist", "file"]


def _run(cmd: list[str], timeout: int = 900) -> subprocess.CompletedProcess:
    # A missing binary or a timeout is an infrastructure problem, not a bad file: let it
    # propagate so the job is retried instead of being failed as "unsupported media".
    return subprocess.run(cmd, check=False, capture_output=True, text=True, errors="replace", timeout=timeout)


def probe(path: Path) -> dict:
    cmd = ["ffprobe", "-v", "error", "-protocol_whitelist", "file", "-print_format", "json",
           "-show_format", "-show_streams"]
    p = _run([*cmd, str(path)])
    if p.returncode != 0:  # truncated files: one lenient retry
        p = _run([*cmd, "-err_detect", "ignore_err", str(path)])
    if p.returncode != 0:
        raise PipelineError(ErrorCode.UNSUPPORTED_MEDIA, p.stderr[-300:])
    return json.loads(p.stdout)


def mean_db(path: Path, a_index: int, af: str = "anull") -> float:
    """Mean volume (dB) of audio track `a_index` after filter `af`. -91 for silence/undecodable."""
    p = _run(["ffmpeg", *SAFE, "-i", str(path), "-map", f"0:a:{a_index}", "-vn",
              "-af", f"{af},volumedetect", "-f", "null", "-"])
    m = re.search(r"mean_volume: (-?[\d.]+) dB", p.stderr)
    return float(m.group(1)) if m else -91.0


def to_wav(src: Path, a_index: int, pan: str | None, out: Path) -> None:
    """16 kHz, mono, 16-bit PCM. `ignore_err` lets a truncated file yield whatever decodes."""
    cmd = ["ffmpeg", *SAFE, "-y", "-err_detect", "ignore_err", "-i", str(src), "-map", f"0:a:{a_index}",
           "-vn", *(["-af", pan] if pan else []), "-ar", "16000", "-ac", "1", "-c:a", "pcm_s16le", str(out)]
    p = _run(cmd)
    # Non-zero exit with a usable output is a damaged file, not a failure; the caller warns.
    if not out.exists() or out.stat().st_size < 64_000:
        raise PipelineError(ErrorCode.UNSUPPORTED_MEDIA, p.stderr[-300:])


def wav_seconds(path: Path) -> float:
    return max(0, path.stat().st_size - 44) / 32000  # 16 kHz * 2 bytes


def silences(wav: Path, duration: float) -> list[tuple[float, float]]:
    p = _run(["ffmpeg", *SAFE, "-i", str(wav), "-af", "silencedetect=noise=-35dB:d=0.4", "-f", "null", "-"])
    starts = [float(x) for x in re.findall(r"silence_start: (-?[\d.]+)", p.stderr)]
    ends = [float(x) for x in re.findall(r"silence_end: ([\d.]+)", p.stderr)]
    ends += [duration] * (len(starts) - len(ends))  # a silence that runs to the end of the file
    return list(zip(starts, ends))


def cut(wav: Path, start: float, end: float, out: Path) -> None:
    _run(["ffmpeg", *SAFE, "-y", "-ss", f"{start:.3f}", "-to", f"{end:.3f}", "-i", str(wav),
          "-c:a", "pcm_s16le", str(out)])
