"""Authorized workspace imports, intentionally independent of legacy page extraction."""

import re
from pathlib import Path
from time import monotonic
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx

from app.config import settings
from app.ingest.urlsafe import check_url

YOUTUBE_ID = re.compile(r"[\w-]{11}", re.ASCII)
CLIP_ID = re.compile(r"[\w-]{2,160}", re.ASCII)
FALLBACK = "This link cannot be imported with the available permissions. Upload the media or its captions instead."


class ImportRejected(ValueError):
    pass


def _parts(url: str):
    try:
        parts = urlsplit(url)
        if (parts.scheme == "https" and parts.hostname and parts.port in (None, 443)
                and not parts.username and not parts.password and not parts.fragment
                and not any(char.isspace() for char in url)):
            return parts
    except ValueError:
        pass
    raise ImportRejected("Use an HTTPS link without embedded credentials.")


def _origin(parts) -> str:
    return f"https://{parts.hostname}"


def classify(url: str) -> tuple[str, str]:
    parts = _parts(url)
    host = parts.hostname
    route = parts.path.strip("/").split("/")
    if host in ("youtube.com", "www.youtube.com", "m.youtube.com", "youtu.be"):
        if host == "youtu.be" and len(route) == 1:
            media_id = route[0]
        elif route == ["watch"]:
            media_id = parse_qs(parts.query).get("v", [""])[0]
        else:
            media_id = route[1] if len(route) == 2 and route[0] == "shorts" else ""
        if YOUTUBE_ID.fullmatch(media_id):
            return "youtube", media_id
    elif host in ("clips.twitch.tv", "www.twitch.tv", "twitch.tv"):
        if host == "clips.twitch.tv" and len(route) == 1 and CLIP_ID.fullmatch(route[0]):
            return "twitch", route[0]
        if len(route) == 3 and route[1] == "clip" and CLIP_ID.fullmatch(route[2]):
            return "twitch", route[2]
    elif _origin(parts) in settings.workspace_direct_origins:
        return "direct", url
    raise ImportRejected(FALLBACK)


def provider_config(provider: str) -> tuple[str, str, str, str, str]:
    if provider == "youtube":
        result = (settings.workspace_google_client_id, settings.workspace_google_client_secret,
                  "https://accounts.google.com/o/oauth2/v2/auth", "https://oauth2.googleapis.com/token",
                  "https://www.googleapis.com/auth/youtube.force-ssl")
    else:
        result = (settings.workspace_twitch_client_id, settings.workspace_twitch_client_secret,
                  "https://id.twitch.tv/oauth2/authorize", "https://id.twitch.tv/oauth2/token",
                  "channel:manage:clips editor:manage:clips")
    if not all((result[0], result[1], settings.workspace_import_redirect)):
        raise ImportRejected(FALLBACK)
    return result


def authorization_url(provider: str, state: str) -> str:
    client_id, _, authorize, _, scope = provider_config(provider)
    query = urlencode({
        'client_id': client_id, 'redirect_uri': settings.workspace_import_redirect,
        'response_type': 'code', 'scope': scope, 'state': state,
    })
    return f"{authorize}?{query}"


def client() -> httpx.Client:
    return httpx.Client(timeout=httpx.Timeout(10, connect=4), trust_env=False, follow_redirects=False)


def _json(response: httpx.Response) -> dict:
    if response.is_redirect:
        raise ImportRejected(FALLBACK)
    response.raise_for_status()
    result = response.json()
    if not isinstance(result, dict):
        raise ImportRejected(FALLBACK)
    return result


def exchange(http: httpx.Client, provider: str, code: str) -> str:
    client_id, secret, _, token_url, _ = provider_config(provider)
    response = _json(http.post(token_url, data={
        "client_id": client_id, "client_secret": secret, "code": code,
        "grant_type": "authorization_code", "redirect_uri": settings.workspace_import_redirect,
    }))
    if not response.get("access_token"):
        raise ImportRejected(FALLBACK)
    return response["access_token"]


def _bounded(response: httpx.Response, limit: int):
    if response.is_redirect:
        raise ImportRejected("The media redirected to another address. Upload the file instead.")
    response.raise_for_status()
    length = response.headers.get("content-length", "")
    if length.isdecimal() and int(length) > limit:
        raise ImportRejected("The source exceeds the configured size limit.")
    size = 0
    deadline = monotonic() + 25
    for block in response.iter_bytes(64 * 1024):
        size += len(block)
        if size > limit or monotonic() > deadline:
            raise ImportRejected("The source exceeds the download limit. Upload the file instead.")
        yield block


def youtube_captions(http: httpx.Client, access: str, media_id: str, limit: int) -> bytes:
    api = "https://www.googleapis.com/youtube/v3/captions"
    headers = {"Authorization": f"Bearer {access}"}
    tracks = _json(http.get(api, params={"part": "snippet", "videoId": media_id}, headers=headers))
    available = [
        track for track in tracks.get("items", [])
        if re.fullmatch(r"[\w=-]{1,256}", track.get("id", ""))
        and track.get("snippet", {}).get("language", "").lower().split("-")[0] == "en"
        and not track.get("snippet", {}).get("isDraft")
        and track.get("snippet", {}).get("status") == "serving"
    ]
    if not available:
        raise ImportRejected("No authorized English caption track is available. Upload a caption or media file.")
    available.sort(key=lambda track: track["snippet"].get("trackKind") == "ASR")
    with http.stream("GET", f"{api}/{available[0]['id']}", params={"tfmt": "vtt"}, headers=headers) as response:
        return b"".join(_bounded(response, limit))


def twitch_clip(http: httpx.Client, access: str, media_id: str) -> str:
    identity = _json(http.get("https://id.twitch.tv/oauth2/validate", headers={"Authorization": f"OAuth {access}"}))
    if identity.get("client_id") != settings.workspace_twitch_client_id or not identity.get("user_id"):
        raise ImportRejected(FALLBACK)
    headers = {"Client-Id": settings.workspace_twitch_client_id, "Authorization": f"Bearer {access}"}
    api = "https://api.twitch.tv/helix/clips"
    clips = _json(http.get(api, params={"id": media_id}, headers=headers)).get("data", [])
    if not clips or not clips[0].get("broadcaster_id"):
        raise ImportRejected(FALLBACK)
    response = _json(http.get(f"{api}/downloads", headers=headers, params={
        "clip_id": media_id, "editor_id": identity["user_id"], "broadcaster_id": clips[0]["broadcaster_id"],
    })).get("data", [])
    url = response[0].get("landscape_download_url") if response else None
    if not url:
        raise ImportRejected(FALLBACK)
    return url


def download_media(http: httpx.Client, url: str, path: Path, limit: int, origins: list[str]) -> None:
    if _origin(_parts(url)) not in origins:
        raise ImportRejected(FALLBACK)
    check_url(url)
    try:
        with http.stream("GET", url) as response:
            content_type = response.headers.get("content-type", "").split(";")[0].lower()
            if not (content_type.startswith(("audio/", "video/")) or content_type in
                    ("application/octet-stream", "application/ogg", "application/mp4")):
                raise ImportRejected("This link does not return an audio or video file.")
            with path.open("xb") as output:
                for chunk in _bounded(response, limit):
                    output.write(chunk)
        if path.stat().st_size == 0:
            raise ImportRejected("The recording is empty.")
    except Exception:
        path.unlink(missing_ok=True)
        raise
