"""Convert uploaded SRT and WebVTT into internal timed evidence."""

import re
from dataclasses import dataclass

TIMESTAMP = r"(?:\d{1,3}:)?[0-5]\d:[0-5]\d[.,]\d{3}"
CUE = re.compile(rf"^({TIMESTAMP})[ \t]+-->[ \t]+({TIMESTAMP})(?:[ \t]+.*)?$")
MAX_BYTES = 2 * 1024 * 1024
MAX_CUES = 20_000
MAX_CUE_LENGTH = 2000


@dataclass(frozen=True)
class Segment:
    start_ms: int
    end_ms: int
    text: str


def _milliseconds(timestamp: str) -> int:
    whole, ms = timestamp.replace(",", ".").split(".")
    seconds = 0
    for component in whole.split(":"):
        seconds = seconds * 60 + int(component)
    return seconds * 1000 + int(ms)


def parse(raw: bytes, max_duration_minutes: int) -> list[Segment]:
    if len(raw) > MAX_BYTES:
        raise ValueError("Caption files must be 2 MB or smaller.")
    try:
        content = raw.decode("utf-8-sig").replace("\r\n", "\n").replace("\r", "\n").strip()
    except UnicodeDecodeError:
        raise ValueError("Use an SRT or VTT caption file saved as UTF-8.") from None
    if "\x00" in content:
        raise ValueError("This caption file contains unsupported characters.")
    blocks = re.split(r"\n[ \t]*\n", content)
    first_line = blocks[0].split("\n", 1)[0]
    is_vtt = first_line == "WEBVTT" or first_line.startswith(("WEBVTT ", "WEBVTT\t"))
    if is_vtt:
        blocks = blocks[1:]
    segments = []
    for block in blocks:
        lines = block.split("\n")
        if is_vtt and (lines[0] in ("NOTE", "STYLE", "REGION") or lines[0].startswith(("NOTE ", "NOTE\t"))):
            continue
        timing_line = 0 if "-->" in lines[0] else 1
        if timing_line >= len(lines):
            raise ValueError("A caption cue is missing its time range.")
        match = CUE.fullmatch(lines[timing_line].strip())
        if match is None:
            raise ValueError("A caption cue has an invalid time range.")
        start, end = map(_milliseconds, match.groups())
        value = " ".join(" ".join(lines[timing_line + 1:]).split())
        if end <= start or end > max_duration_minutes * 60_000 or (segments and start < segments[-1].start_ms):
            raise ValueError("Caption times must be ordered and within the source duration limit.")
        if not value or len(value) > MAX_CUE_LENGTH:
            raise ValueError("Caption cues must contain readable text of at most 2,000 characters.")
        segments.append(Segment(start, end, value))
        if len(segments) > MAX_CUES:
            raise ValueError("This caption file has too many cues.")
    if not segments:
        raise ValueError("No timed caption cues were found.")
    return segments
