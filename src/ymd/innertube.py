"""The few YouTube Music (InnerTube) calls ymd needs."""

import re
from dataclasses import dataclass
from datetime import datetime, timezone

import requests

from ymd import YmdError, http
from ymd.media import best_thumbnail, strip_playlist_prefix

YTM_BASE = "https://music.youtube.com/youtubei/v1"
YTM_KEY = "AIzaSyC9XL3ZjWddXya6X74dJoCTL-WEYFDNX30"  # public web client key
USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)
HANDLE_CHANNEL_ID = re.compile(r"browseId.{0,16}?(UC[A-Za-z0-9_-]{22})", re.S)


@dataclass
class DiscographyRelease:
    title: str
    release_type: str | None
    year: int | None
    playlist_id: str | None
    browse_id: str | None
    cover_url: str | None


def _post(endpoint, body):
    client_version = f"1.{datetime.now(timezone.utc):%Y%m%d}.01.00"
    context = {"client": {"clientName": "WEB_REMIX", "clientVersion": client_version}, "user": {}}
    try:
        response = http.post(
            f"{YTM_BASE}/{endpoint}",
            params={"alt": "json", "key": YTM_KEY, "prettyPrint": "false"},
            headers={"User-Agent": USER_AGENT, "Origin": "https://music.youtube.com"},
            json={**body, "context": context},
        )
    except requests.RequestException as error:
        raise YmdError(f"YouTube Music request to {endpoint} failed: {error}") from error
    if not response.ok:
        raise YmdError(
            f"YouTube Music {endpoint} returned HTTP {response.status_code}: {response.text[:300]}"
        )
    try:
        return response.json()
    except ValueError as error:
        raise YmdError(f"YouTube Music {endpoint} returned invalid JSON: {error}") from error


def discography(browse_id):
    """Returns (artist name, releases) for an artist's MPAD discography page."""
    response = _post("browse", {"browseId": browse_id})
    artist = _artist_name(response) or "Unknown Artist"
    releases = []
    seen = set()
    seen_tokens = set()
    while True:
        for item in _find_all(response, "musicTwoRowItemRenderer"):
            release = _parse_release(item)
            if release is None:
                continue
            key = release.playlist_id or release.browse_id or release.title
            if key not in seen:
                seen.add(key)
                releases.append(release)
        command = _find(response, "continuationCommand")
        token = command.get("token") if isinstance(command, dict) else None
        if not token or token in seen_tokens:
            return artist, releases
        seen_tokens.add(token)
        response = _post("browse", {"continuation": token})


def channel_id_from_handle(handle):
    handle = handle.lstrip("@")
    try:
        response = http.get(
            f"https://music.youtube.com/@{handle}", headers={"User-Agent": USER_AGENT}
        )
    except requests.RequestException as error:
        raise YmdError(f"could not resolve artist handle @{handle}: {error}") from error
    if not response.ok:
        raise YmdError(f"resolving artist handle @{handle} returned HTTP {response.status_code}")
    match = HANDLE_CHANNEL_ID.search(response.text)
    if not match:
        raise YmdError(f"could not find a channel id for @{handle}")
    return match[1]


def ytmusic_lyrics(video_id):
    response = _post("next", {
        "videoId": video_id,
        "playlistId": f"RDAMVM{video_id}",
        "watchEndpointMusicSupportedConfigs": {
            "watchEndpointMusicConfig": {
                "hasPersistentPlaylistPanel": True,
                "musicVideoType": "MUSIC_VIDEO_TYPE_ATV",
            }
        },
    })
    lyrics_id = _find_string(response, "browseId", ("MPLYt",))
    if lyrics_id is None:
        return None
    shelf = _find(_post("browse", {"browseId": lyrics_id}), "musicDescriptionShelfRenderer")
    text = _runs_text(shelf.get("description")) if isinstance(shelf, dict) else None
    return text.replace("\r\n", "\n").replace("\r", "\n").strip() or None if text else None


def clean_playlist_title(title):
    """Drops the prefix YouTube Music adds to playlist pages ("Album - Zanmu")."""
    return strip_playlist_prefix(title) or title.strip()


def _find_all(value, key):
    """Yields every value stored under `key`, at any depth."""
    if isinstance(value, dict):
        if key in value:
            yield value[key]
        for child in value.values():
            yield from _find_all(child, key)
    elif isinstance(value, list):
        for child in value:
            yield from _find_all(child, key)


def _find(value, key):
    return next(_find_all(value, key), None)


def _find_string(value, key, prefixes):
    return next(
        (v for v in _find_all(value, key) if isinstance(v, str) and v.startswith(prefixes)), None
    )


def _runs_text(value):
    if not isinstance(value, dict):
        return None
    if isinstance(value.get("simpleText"), str):
        return value["simpleText"]
    return "".join(run.get("text") or "" for run in value.get("runs") or []) or None


def _dig(value, *keys):
    for key in keys:
        if not isinstance(value, dict):
            return None
        value = value.get(key)
    return value


def _parse_release(item):
    title = _runs_text(item.get("title"))
    if title is None:
        return None
    release_type, year = parse_subtitle(_runs_text(item.get("subtitle")) or "")
    thumbnails = _dig(
        item, "thumbnailRenderer", "musicThumbnailRenderer", "thumbnail", "thumbnails"
    )
    return DiscographyRelease(
        title=title,
        release_type=release_type,
        year=year,
        playlist_id=_find_string(item, "playlistId", ("OLAK5uy_", "VLOLAK5uy_")),
        browse_id=_dig(item, "navigationEndpoint", "browseEndpoint", "browseId"),
        cover_url=best_thumbnail(thumbnails),
    )


def parse_subtitle(subtitle):
    release_type = subtitle.split("•")[0].strip() or None
    year = next((int(n) for n in re.findall(r"[0-9]+", subtitle) if len(n) == 4), None)
    return release_type, year


def _artist_name(response):
    for header in ("musicHeaderRenderer", "musicImmersiveHeaderRenderer"):
        found = _find(response, header)
        title = _runs_text(found.get("title")) if isinstance(found, dict) else None
        if title and title.strip():
            return title.strip()
    return None
