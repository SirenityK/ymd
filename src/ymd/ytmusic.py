"""YouTube Music data, through ytmusicapi."""

import re
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass, field

import requests
from ytmusicapi import YTMusic
from ytmusicapi.exceptions import YTMusicError, YTMusicServerError

from ymd import YmdError
from ymd.media import strip_topic

# "(Official Video)" says nothing about the song, but "(Official Live Video)" is another version.
VIDEO_NOISE = re.compile(
    r"\s*[(\[](?![^)\]]*\b(?:acoustic|cover|demo|edit|instrumental|karaoke|live|remix|slowed|sped"
    r"|unplugged|version)\b)[^)\]]*(?:official|video|lyric|visuali)[^)\]]*[)\]]", re.I,
)
FEATURING = re.compile(r"\s*[(\[](?:feat|ft)\b[^)\]]*[)\]]", re.I)

_local = threading.local()


@dataclass
class Track:
    id: str
    title: str
    artist: str = ""
    duration: str = ""

    def __str__(self):
        text = f"{self.title} — {self.artist}" if self.artist else self.title
        return f"{text} ({self.duration})" if self.duration else text


@dataclass
class Match:
    """What YouTube Music knows about a video id."""

    listed: Track | None  # None when the id is dead
    song: Track | None  # the song itself, or the exact match for a video
    candidates: list[Track] = field(default_factory=list)  # Songs results for a video


@contextmanager
def _client(action):
    """This thread's client. Failures become YmdError; when YouTube changes a
    response, ytmusicapi's parsers fail with plain lookup errors."""
    if not hasattr(_local, "client"):
        _local.client = YTMusic()
    try:
        yield _local.client
    except (YTMusicError, requests.RequestException, LookupError, TypeError, ValueError) as error:
        raise YmdError(
            f"YouTube Music could not {action}: {type(error).__name__}: {error}"
        ) from error


def discography(channel_id):
    """Returns (artist name, releases), releases being ytmusicapi album dicts."""
    with _client(f"list the releases of {channel_id}") as client:
        # Artists with few releases get no link to their MPAD page, but it exists
        # anyway and lists every type of release when called without params.
        releases = client.get_artist_albums(f"MPAD{channel_id}", params="", limit=None)
        artist = client.get_artist(channel_id).get("name") or "Unknown Artist"
    # The artist page shows one edition of each release; deluxe editions and the
    # like are only linked from that edition's own page.
    with ThreadPoolExecutor(4) as pool:
        albums = list(pool.map(_album, (item["browseId"] for item in releases)))
        others = {
            other["browseId"]: other
            for album in albums for other in album.get("other_versions") or []
        }
        for item in releases:
            others.pop(item["browseId"], None)
        other_albums = list(pool.map(_album, others))
    listed = [
        {**item, "tracks": album.get("trackCount"), "isExplicit": album.get("isExplicit")}
        for item, album in zip(releases, albums)
    ]
    hidden = [
        {**other, "year": album.get("year"), "tracks": album.get("trackCount"),
         "playlistId": album.get("audioPlaylistId")}
        for other, album in zip(others.values(), other_albums)
    ]
    return artist, merge_editions(listed, hidden)


def merge_editions(listed, hidden):
    """Adds the hidden editions to the listed releases, one per title and type: the
    one with the most tracks, then the explicit one, then the listed one."""
    def key(item):
        return item["title"].casefold(), item.get("type")

    def rank(item):
        return item.get("tracks") or 0, bool(item.get("isExplicit"))

    releases = list(listed)
    positions = {key(item): position for position, item in enumerate(releases)}
    for item in hidden:
        position = positions.setdefault(key(item), len(releases))
        if position == len(releases):
            releases.append(item)
        elif rank(item) > rank(releases[position]):
            releases[position] = item
    return releases


def _album(browse_id):
    with _client(f"get the release {browse_id}") as client:
        return client.get_album(browse_id)


def plain_lyrics(video_id):
    with _client(f"get the lyrics of {video_id}") as client:
        lyrics_id = client.get_watch_playlist(video_id, limit=1).get("lyrics")
        found = client.get_lyrics(lyrics_id) if lyrics_id else None
        return found["lyrics"] if found else None


def match_song(video_id, title=None, channel=None):
    """Finds the song (audio-only track) behind a video id. `title` and `channel`
    come from the playlist and are all there is to search for once a video is gone."""
    with _client(f"look up {video_id}") as client:
        try:
            tracks = client.get_watch_playlist(video_id, limit=1)["tracks"]
        except YTMusicServerError as error:
            if not str(error).startswith("No content"):  # how some dead ids are answered
                raise
            tracks = []
        # Other dead ids get an unrelated song back, so check the id.
        raw = tracks[0] if tracks and tracks[0]["videoId"] == video_id else None
        listed = _track(raw) if raw else None
        if raw and raw.get("videoType") == "MUSIC_VIDEO_TYPE_ATV":
            return Match(listed, listed)
        if raw:
            title = title or raw["title"]
            channel = channel or next(iter(_artists(raw)), None)
        title, artist = song_query(title or "", channel or "")
        if not _title_key(title):
            return Match(listed, None)
        results = [
            result for result in client.search(f"{artist} {title}".strip(), filter="songs")
            if result.get("videoId")
        ]
        song = find_song(results, title, artist)
        return Match(listed, _track(song) if song else None, [_track(r) for r in results])


def _artists(raw):
    return [artist["name"] for artist in raw.get("artists") or []]  # some songs credit nobody


def _track(raw):
    return Track(
        raw["videoId"], raw["title"], ", ".join(_artists(raw)),
        raw.get("length") or raw.get("duration") or "",
    )


def song_query(title, channel):
    """Turns a video's title and channel into the song title and artist to look for."""
    artist = strip_topic(channel).removesuffix("VEVO").strip()
    title = VIDEO_NOISE.sub("", title)
    prefix, dash, rest = title.partition(" - ")
    if dash and _key(prefix) == _key(artist):
        title = rest
    return title.strip(), artist


def _key(text):
    return "".join(ch for ch in text.lower() if ch.isalnum())


def _title_key(title):
    """Songs often carry a "(feat. X)" credit that playlists and videos leave out."""
    return _key(FEATURING.sub("", title))


def find_song(results, title, artist):
    """The first result with exactly this title and artist: no covers or "slowed" edits."""
    if not _key(artist):
        return None
    return next((
        result for result in results
        if _title_key(result["title"]) == _title_key(title)
        and any(_key(name) == _key(artist) for name in _artists(result))
    ), None)
