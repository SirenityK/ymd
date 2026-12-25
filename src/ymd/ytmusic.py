"""YouTube Music data, through ytmusicapi."""

import threading
from contextlib import contextmanager

import requests
from ytmusicapi import YTMusic
from ytmusicapi.exceptions import YTMusicError

from ymd import YmdError

_local = threading.local()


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
        return client.get_artist(channel_id).get("name") or "Unknown Artist", releases


def plain_lyrics(video_id):
    with _client(f"get the lyrics of {video_id}") as client:
        lyrics_id = client.get_watch_playlist(video_id, limit=1).get("lyrics")
        found = client.get_lyrics(lyrics_id) if lyrics_id else None
        return found["lyrics"] if found else None
