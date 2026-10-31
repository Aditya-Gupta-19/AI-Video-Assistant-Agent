"""Download the media behind a link into `dest`.

Direct media links (an .mp4/.mp3 URL) are fetched by us, hop by hop, so every redirect is checked by urlsafe.
Anything else is a web page and goes to yt-dlp restricted to its known-site extractors (the generic extractor,
which would follow any URL a page points at, is switched off). Some sites refuse downloads from
servers; that surfaces as LINK_BLOCKED and the user is told to upload the file instead. We do not
try to get around those blocks."""
import logging
import time
from pathlib import Path
from urllib.parse import unquote, urljoin, urlsplit

import httpx

from app.errors import ErrorCode, PipelineError
from app.ingest.urlsafe import check_url

log = logging.getLogger(__name__)

MAX_HOPS = 5
DEADLINE = 15 * 60  # seconds for one download
MEDIA_TYPES = {"application/octet-stream", "binary/octet-stream", "application/ogg", "application/mp4"}


def fetch_url(url: str, dest: Path, limit_bytes: int, max_minutes: int, client: httpx.Client | None = None) -> dict:
    """Returns {"title", "description", "bytes"} and leaves the media at `dest`."""
    found = _fetch_direct(url, dest, limit_bytes, client)
    if found is None:
        found = _fetch_ytdlp(url, dest, limit_bytes, max_minutes)
    return found


def _fetch_direct(url: str, dest: Path, limit: int, client: httpx.Client | None) -> dict | None:
    """The file if `url` serves media directly; None if it is a page (or unreachable by plain GET)."""
    own = client is None
    client = client or httpx.Client(timeout=httpx.Timeout(20, read=30), headers={"User-Agent": "Mozilla/5.0"})
    try:
        current = url
        for _ in range(MAX_HOPS + 1):
            check_url(current)  # every hop, not just the first
            with client.stream("GET", current, follow_redirects=False) as r:
                if r.is_redirect:
                    current = urljoin(current, r.headers.get("location", ""))
                    continue
                kind = r.headers.get("content-type", "").split(";")[0].strip().lower()
                if r.status_code != 200 or not (kind.startswith(("video/", "audio/")) or kind in MEDIA_TYPES):
                    return None
                return _save(r, dest, limit, unquote(Path(urlsplit(current).path).name))
        raise PipelineError(ErrorCode.LINK_BLOCKED, "too many redirects")
    except httpx.HTTPError as e:
        raise PipelineError(ErrorCode.LINK_BLOCKED, f"download failed: {e}") from e
    finally:
        if own:
            client.close()


def _save(r: httpx.Response, dest: Path, limit: int, name: str) -> dict:
    if int(r.headers.get("content-length") or 0) > limit:
        raise PipelineError(ErrorCode.TOO_LARGE)
    size, start = 0, time.monotonic()
    try:
        with dest.open("wb") as f:
            for part in r.iter_bytes(65536):
                size += len(part)
                if size > limit:
                    raise PipelineError(ErrorCode.TOO_LARGE)
                if time.monotonic() - start > DEADLINE:
                    raise PipelineError(ErrorCode.LINK_BLOCKED, "download took too long")
                f.write(part)
    except BaseException:
        dest.unlink(missing_ok=True)
        raise
    return {"title": Path(name).stem.replace("_", " ").replace("-", " "), "description": "", "bytes": size}


def _fetch_ytdlp(url: str, dest: Path, limit: int, max_minutes: int) -> dict:
    import yt_dlp
    from yt_dlp.utils import DownloadError

    opts = {
        "format": "bestaudio/best", "outtmpl": str(dest), "quiet": True, "no_warnings": True, "noplaylist": True,
        "max_filesize": limit, "socket_timeout": 20, "retries": 2, "noprogress": True,
        "allowed_extractors": ["default", "-generic"],
    }
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=False)
            if info.get("is_live"):
                raise PipelineError(ErrorCode.LINK_BLOCKED, "live streams are not supported")
            if (info.get("duration") or 0) > max_minutes * 60:
                raise PipelineError(ErrorCode.TOO_LONG, f"{info['duration'] / 60:.0f} min")
            ydl.download([url])
    except DownloadError as e:
        raise PipelineError(ErrorCode.LINK_BLOCKED, str(e)[:300]) from e
    # yt-dlp may add an extension to the template; settle on exactly `dest`.
    if not dest.exists():
        extra = next(iter(dest.parent.glob(dest.name + ".*")), None)
        if extra is None:
            raise PipelineError(ErrorCode.LINK_BLOCKED, "nothing was downloaded")
        extra.replace(dest)
    if dest.stat().st_size > limit:
        dest.unlink(missing_ok=True)
        raise PipelineError(ErrorCode.TOO_LARGE)
    return {"title": info.get("title") or "", "description": (info.get("description") or "")[:300],
            "bytes": dest.stat().st_size}
