"""yt-dlp, used as a library.

Options go through yt-dlp's own argument parser, so its defaults and the user's
yt-dlp configuration file apply exactly as they do on the command line."""

import json
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

import yt_dlp
from yt_dlp.utils import YoutubeDLError

from ymd import YmdError
from ymd.media import STAGING_AUDIO_EXTENSIONS

FORMAT_SELECTORS = {
    "opus": "bestaudio[ext=webm][acodec=opus]/bestaudio[acodec=opus]/bestaudio",
    "m4a": "bestaudio[ext=m4a][acodec^=mp4a]/bestaudio[acodec^=mp4a]/bestaudio",
}
UNAVAILABLE_TITLES = {"", "[deleted video]", "[private video]", "deleted video", "private video"}

_options_lock = threading.Lock()


@dataclass
class FlatEntry:
    index: int  # 1-based position in the playlist, counting unavailable entries
    id: str
    title: str | None = None
    channel: str | None = None
    uploader: str | None = None
    url: str | None = None


@dataclass
class FlatPlaylist:
    title: str | None
    entries: list[FlatEntry]
    thumbnails: list[dict] = field(default_factory=list)
    playlist_count: int | None = None
    channel: str | None = None
    uploader: str | None = None
    nested: bool = False

    @property
    def total_tracks(self):
        return self.playlist_count or len(self.entries)


@dataclass
class StagedTrack:
    info: dict
    path: Path

    @property
    def id(self):
        return self.info["id"]

    def is_complete(self):
        size = self.path.stat().st_size if self.path.is_file() else 0
        if size == 0:
            return False
        expected = self.info.get("filesize")
        # yt-dlp rewrites the container of m4a downloads, which changes their size.
        if expected and self.path.suffix != ".m4a":
            return size == expected
        expected = expected or self.info.get("filesize_approx") or 0
        return size + max(expected // 50, 65_536) >= expected

    def remove(self):
        self.path.unlink(missing_ok=True)
        self.path.with_name(f"{self.id}.info.json").unlink(missing_ok=True)


class _YoutubeDL(yt_dlp.YoutubeDL):
    """Keeps what yt-dlp writes to stderr, and shows it only when verbose."""

    def __init__(self, arguments, cookies, verbose):
        self.captured = []
        self.show_stderr = verbose
        if cookies:
            arguments = [*arguments, "--cookies", str(cookies)]
        with _options_lock:
            options = yt_dlp.parse_options(["--no-warnings", *arguments]).ydl_opts
        super().__init__(options)

    def to_stderr(self, message, only_once=False):
        self.captured.append(message)
        if self.show_stderr:
            super().to_stderr(message, only_once)

    @property
    def stderr(self):
        return "\n".join(self.captured).strip()


def _cookie_variants(cookies, verbose):
    yield cookies
    if cookies:
        if verbose:
            print("yt-dlp: retrying without cookies", file=sys.stderr)
        yield None


def _resolve(url, arguments, cookies, verbose):
    detail = ""
    for variant in _cookie_variants(cookies, verbose):
        for attempt in range(2):
            if attempt:
                time.sleep(2)
            info = None
            try:
                with _YoutubeDL(["-J", *arguments], variant, verbose) as ydl:
                    info = ydl.sanitize_info(ydl.extract_info(url, download=False))
                detail = ydl.stderr
                if info and not ydl._download_retcode:
                    return info
            except YoutubeDLError as error:
                detail = str(error)
    if len(detail) > 800:
        detail = f"…{detail[-800:]}"
    raise YmdError(f"yt-dlp could not resolve {url}: {detail}")


def resolve_flat(url, cookies, verbose):
    return parse_flat_playlist(_resolve(url, ["--flat-playlist"], cookies, verbose), url)


def resolve_video(url, cookies, verbose):
    info = _resolve(url, ["--no-playlist"], cookies, verbose)
    if not info.get("id"):
        raise YmdError(f"yt-dlp returned no video id for {url}")
    return info


def channel_id(url):
    """The channel id behind a channel URL such as youtube.com/@handle."""
    info = _resolve(url, ["--flat-playlist", "--playlist-items", "0"], None, False)
    if not info.get("channel_id"):
        raise YmdError(f"could not find a channel id for {url}")
    return info["channel_id"]


def download(urls, staging, cookies, audio_format, verbose, *, playlist_items=None,
             no_playlist=False):
    """Downloads into `staging` and returns yt-dlp's stderr. Errors on single
    tracks do not raise; callers check what arrived."""
    arguments = [
        "--ignore-errors", "--write-info-json", "--no-write-playlist-metafiles",
        "-f", FORMAT_SELECTORS[audio_format],
        "-o", f"{str(staging).replace('%', '%%')}/%(id)s.%(ext)s",
    ]
    if playlist_items:
        arguments += ["--playlist-items", ",".join(map(str, playlist_items))]
    if no_playlist:
        arguments.append("--no-playlist")
    if not sys.stdout.isatty():
        arguments.append("--newline")
    stderr = ""
    for variant in _cookie_variants(cookies, verbose):
        try:
            with _YoutubeDL(arguments, variant, verbose) as ydl:
                ydl.download(urls)
            stderr = ydl.stderr
        except YoutubeDLError as error:
            stderr = str(error)
        if not any(text in stderr.lower() for text in ("rate-limited", "rate limit")):
            break
    return stderr


def scan_staged_tracks(directory):
    tracks = []
    for path in sorted(directory.glob("*.info.json")):
        stem = path.name.removesuffix(".info.json")
        candidates = (directory / f"{stem}.{ext}" for ext in STAGING_AUDIO_EXTENSIONS)
        audio = next((candidate for candidate in candidates if candidate.is_file()), None)
        if audio is None:
            continue
        try:
            info = json.loads(path.read_bytes())
        except ValueError as error:
            raise YmdError(f"could not parse {path}: {error}") from error
        if info.get("id"):
            tracks.append(StagedTrack(info, audio))
    tracks.sort(key=lambda track: track.info.get("playlist_index") or sys.maxsize)
    return tracks


def usable_staged_tracks(directory, wanted_ids):
    """The complete staged tracks in `wanted_ids`; incomplete ones are deleted."""
    tracks = []
    for track in scan_staged_tracks(directory):
        if not track.is_complete():
            track.remove()
        elif track.id in wanted_ids:
            tracks.append(track)
    return tracks


def parse_flat_playlist(value, url=""):
    channel, uploader = value.get("channel"), value.get("uploader")
    entries = []
    nested = False

    def add(raw, index, parent):
        if not raw or not raw.get("id"):
            return
        title = raw.get("title")
        if title is not None and title.strip().lower() in UNAVAILABLE_TITLES:
            title = None
        entries.append(FlatEntry(
            index=index,
            id=raw["id"],
            title=title,
            channel=raw.get("channel") or parent.get("channel"),
            uploader=raw.get("uploader") or parent.get("uploader"),
            url=raw.get("url") or None,
        ))

    for position, entry in enumerate(value.get("entries") or [], 1):
        if entry and entry.get("entries") is not None:
            nested = True  # a channel page: one playlist per tab
            parent = {
                "channel": entry.get("channel") or channel,
                "uploader": entry.get("uploader") or uploader,
            }
            for child in entry["entries"]:
                add(child, len(entries) + 1, parent)
        else:
            add(entry, position, {})

    if not entries and value.get("id"):
        entries.append(FlatEntry(1, value["id"], value.get("title"), channel, uploader))
    if not entries:
        raise YmdError(f"yt-dlp returned no usable entries for {url}")
    return FlatPlaylist(
        title=value.get("title"),
        entries=entries,
        thumbnails=value.get("thumbnails") or [],
        playlist_count=len(entries) if nested else value.get("playlist_count"),
        channel=channel,
        uploader=uploader,
        nested=nested,
    )
