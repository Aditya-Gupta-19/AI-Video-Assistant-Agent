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


def probe(path: Path, timeout: int = 900) -> dict:
    cmd = ["ffprobe", "-v", "error", "-protocol_whitelist", "file", "-print_format", "json",
           "-show_format", "-show_streams"]
    p = _run([*cmd, str(path)], timeout=timeout)
    if p.returncode != 0:  # truncated files: one lenient retry
        p = _run([*cmd, "-err_detect", "ignore_err", str(path)], timeout=timeout)
    if p.returncode != 0:
        raise PipelineError(ErrorCode.UNSUPPORTED_MEDIA, p.stderr[-300:])
    return json.loads(p.stdout)


def mean_db(path: Path, a_index: int, af: str = "anull") -> float:
    """Mean volume (dB) of audio track `a_index` after filter `af`. -91 for silence/undecodable."""
    p = _run(["ffmpeg", *SAFE, "-i", str(path), "-map", f"0:a:{a_index}", "-vn",
              "-af", f"{af},volumedetect", "-f", "null", "-"])
    m = re.search(r"mean_volume: (-?[\d.]+) dB", p.stderr)
    return float(m.group(1)) if m else -91.0


def levels(path: Path, a_index: int) -> tuple[float, float, float]:
    """Mean volume (dB) of the left channel, the right channel and their mix, from ONE decode of a stereo track."""
    graph = (f"[0:a:{a_index}]asplit=3[l][r][m];[l]pan=mono|c0=c0,volumedetect[lo];"
             "[r]pan=mono|c0=c1,volumedetect[ro];[m]pan=mono|c0=0.5*c0+0.5*c1,volumedetect[mo]")
    p = _run(["ffmpeg", *SAFE, "-i", str(path), "-filter_complex", graph,
              "-map", "[lo]", "-f", "null", "-", "-map", "[ro]", "-f", "null", "-", "-map", "[mo]", "-f", "null", "-"])
    # ffmpeg numbers the filters in the order they are written above, so sorting by that number gives L, R, mix
    found = sorted((int(n), float(db)) for n, db in
                   re.findall(r"Parsed_volumedetect_(\d+) @ [^\]]*\] mean_volume: (-?[\d.]+) dB", p.stderr))
    dbs = [db for _, db in found]
    return tuple(dbs) if len(dbs) == 3 else (-91.0, -91.0, -91.0)


SILENCE = "silencedetect=noise=-35dB:d=0.4"


def _silences(stderr: str, duration: float) -> list[tuple[float, float]]:
    starts = [float(x) for x in re.findall(r"silence_start: (-?[\d.]+)", stderr)]
    ends = [float(x) for x in re.findall(r"silence_end: ([\d.]+)", stderr)]
    ends += [duration] * (len(starts) - len(ends))  # a silence that runs to the end of the file
    return list(zip(starts, ends))


def to_wav(src: Path, a_index: int, pan: str | None, out: Path) -> dict:
    """16 kHz, mono, 16-bit PCM. `ignore_err` lets a truncated file yield whatever decodes.
    The same pass measures the result: returns {"mean_db", "silences"} of the mono signal that was written."""
    mono = pan or "aformat=channel_layouts=mono"  # measure what is written, not the separate channels
    cmd = ["ffmpeg", *SAFE, "-y", "-err_detect", "ignore_err", "-i", str(src), "-map", f"0:a:{a_index}",
           "-vn", "-af", f"{mono},volumedetect,{SILENCE}", "-ar", "16000", "-ac", "1", "-c:a", "pcm_s16le", str(out)]
    p = _run(cmd)
    # Non-zero exit with a usable output is a damaged file, not a failure; the caller warns.
    if not out.exists() or out.stat().st_size < 64_000:
        raise PipelineError(ErrorCode.UNSUPPORTED_MEDIA, p.stderr[-300:])
    m = re.search(r"mean_volume: (-?[\d.]+) dB", p.stderr)
    return {"mean_db": float(m.group(1)) if m else -91.0, "silences": _silences(p.stderr, wav_seconds(out))}


def wav_seconds(path: Path) -> float:
    return max(0, path.stat().st_size - 44) / 32000  # 16 kHz * 2 bytes


def silences(wav: Path, duration: float) -> list[tuple[float, float]]:
    """Only for a job whose normalize result predates the one-pass to_wav (it has no saved silences)."""
    return _silences(_run(["ffmpeg", *SAFE, "-i", str(wav), "-af", SILENCE, "-f", "null", "-"]).stderr, duration)


def cut(wav: Path, start: float, end: float, out: Path) -> None:
    _run(["ffmpeg", *SAFE, "-y", "-ss", f"{start:.3f}", "-to", f"{end:.3f}", "-i", str(wav),
          "-c:a", "pcm_s16le", str(out)])


def excerpt(src: Path, audio_index: int, seconds: int, out: Path) -> bool:
    process = _run(
        ["ffmpeg", *SAFE, "-y", "-i", str(src), "-map", f"0:a:{audio_index}", "-vn",
         "-t", str(seconds), "-ar", "16000", "-ac", "1", "-c:a", "pcm_s16le", str(out)],
        timeout=8,
    )
    return process.returncode == 0 and out.is_file() and out.stat().st_size > 32000
