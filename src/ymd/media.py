"""File names, audio tags, covers and ffmpeg remuxing."""

import base64
import os
import re
import shutil
import subprocess
import unicodedata
from dataclasses import dataclass
from pathlib import Path

import mutagen
import requests
from mutagen import id3
from mutagen._vorbis import VCommentDict
from mutagen.apev2 import APEv2, APETextValue
from mutagen.flac import FLAC, Picture
from mutagen.mp4 import MP4Cover, MP4Tags

from ymd import YmdError, http

LIBRARY_AUDIO_EXTENSIONS = (
    "opus", "ogg", "oga", "m4a", "mp3", "flac", "mka", "wav", "aac", "aif", "aiff", "wma", "wv",
    "ape",
)
STAGING_AUDIO_EXTENSIONS = ("webm", *LIBRARY_AUDIO_EXTENSIONS)

THUMBNAIL_SIZE = re.compile(r"=w[0-9]+-h[0-9]+(?:-[^/?#]*)?")
VIDEO_ID = re.compile(r"(?:[?&]v=|youtu\.be/|/shorts/|/watch/)([A-Za-z0-9_-]{11})")
TRAILING_VIDEO_ID = re.compile(r"\[([A-Za-z0-9_-]{11})\]\Z")
PLAYLIST_PREFIX = re.compile(r"^(?:album|single|ep|playlist)\s*-\s*", re.I)


# --- names -----------------------------------------------------------------


def is_library_audio_file(path):
    return path.suffix[1:].lower() in LIBRARY_AUDIO_EXTENSIONS


def sanitize_component(value):
    chars = (
        "／" if ch in "/\\\0" else " " if unicodedata.category(ch) == "Cc" else ch for ch in value
    )
    name = " ".join("".join(chars).split()).strip(".").strip()
    return truncate_utf8(name, 180) if name else "Unknown"


def truncate_utf8(value, max_bytes):
    data = value.encode()
    if len(data) <= max_bytes:
        return value
    return data[:max_bytes].decode(errors="ignore").rstrip()


def clean_playlist_title(title):
    """Drops the prefix YouTube Music adds to playlist pages ("Album - Zanmu")."""
    return PLAYLIST_PREFIX.sub("", title, count=1).strip() or title.strip()


def extract_video_id(text):
    match = VIDEO_ID.search(text)
    return match[1] if match else None


def format_release_date(date, year):
    date = (date or "").strip()
    if re.match(r"[0-9]{8}", date):
        return f"{date[:4]}-{date[4:6]}-{date[6:8]}"
    if re.match(r"[0-9]{4}", date):
        return re.split(r"[T ]", date)[0]
    return f"{year:04}" if year is not None else None


# --- yt-dlp metadata -------------------------------------------------------


def upgrade_thumbnail_url(url):
    if "googleusercontent.com" in url:
        return THUMBNAIL_SIZE.sub("=w1200-h1200-l90-rj", url, count=1)
    return url


def best_thumbnail(thumbnails):
    """The largest square thumbnail, or else the largest one."""
    def area(t):
        return (t.get("width") or 0) * (t.get("height") or 0)

    # On ties the last one wins: yt-dlp sorts thumbnails from worst to best.
    thumbnails = list(reversed(thumbnails or []))
    square = [t for t in thumbnails if t.get("width") and t.get("width") == t.get("height")]
    chosen = max(square or thumbnails, key=area, default=None)
    if not chosen or not chosen.get("url"):
        return None
    return upgrade_thumbnail_url(chosen["url"])


def info_cover_url(info):
    fallback = info.get("thumbnail")
    return best_thumbnail(info.get("thumbnails")) or (
        upgrade_thumbnail_url(fallback) if fallback else None
    )


def strip_topic(name):
    return name.strip().removesuffix(" - Topic").strip()


def release_artist_from_info(info, fallback):
    names = [
        info.get("album_artist"),
        # First credited artist, so collaborations do not get an "A, B" folder.
        *(info.get("artists") or [])[:1],
        *(info.get(key) for key in ("creator", "channel", "uploader", "artist")),
    ]
    return next((strip_topic(name) for name in names if name and name.strip()), fallback)


def track_artist_from_info(info, fallback):
    for key in ("artist", "creator"):
        if (info.get(key) or "").strip():
            return info[key].strip()
    return fallback


# --- tags ------------------------------------------------------------------

VORBIS_KEYS = {
    "title": "TITLE", "artist": "ARTIST", "album": "ALBUM", "album_artist": "ALBUMARTIST",
    "date": "DATE", "comment": "COMMENT", "lyrics": "LYRICS",
}
MP4_KEYS = {
    "title": "\xa9nam", "artist": "\xa9ART", "album": "\xa9alb", "album_artist": "aART",
    "date": "\xa9day", "comment": "\xa9cmt", "lyrics": "\xa9lyr",
}
ID3_KEYS = {
    "title": "TIT2", "artist": "TPE1", "album": "TALB", "album_artist": "TPE2",
    "date": "TDRC", "comment": "COMM", "lyrics": "USLT",
}
APE_KEYS = {
    "title": "Title", "artist": "Artist", "album": "Album", "album_artist": "Album Artist",
    "date": "Year", "comment": "Comment", "lyrics": "Lyrics",
}


@dataclass
class AudioMeta:
    title: str
    artist: str
    album: str | None
    duration: int | None
    video_id: str | None


def _open(path):
    try:
        audio = mutagen.File(path)
    except (mutagen.MutagenError, OSError) as error:
        raise YmdError(f"could not read audio tags from {path}: {error}") from error
    if audio is None:
        raise YmdError(f"could not read audio tags from {path}: unsupported format")
    return audio


def _open_writable(path):
    audio = _open(path)
    try:
        if audio.tags is None:
            audio.add_tags()
    except (mutagen.MutagenError, NotImplementedError) as error:
        raise YmdError(f"{path} has no writable tag: {error}") from error
    if not isinstance(audio.tags, (VCommentDict, MP4Tags, id3.ID3, APEv2)):
        raise YmdError(f"{path} has no writable tag")
    return audio


def _save(audio, path):
    try:
        audio.save()
    except (mutagen.MutagenError, OSError) as error:
        raise YmdError(f"could not write tags to {path}: {error}") from error


def _strings(value):
    """Every piece of text in a tag value of any format."""
    if isinstance(value, str):
        return [value]
    if isinstance(value, bytes):  # MP4 freeform atoms
        return [value.decode(errors="replace")]
    if isinstance(value, APETextValue):
        return list(value)
    if isinstance(value, id3.Frame):
        text = getattr(value, "text", None) or getattr(value, "url", None) or []
        return [text] if isinstance(text, str) else [str(item) for item in text]
    if isinstance(value, list):
        return [text for item in value for text in _strings(item)]
    return []


def _get(tags, field):
    if isinstance(tags, id3.ID3):
        values = tags.getall(ID3_KEYS[field])
    else:
        keys = (
            VORBIS_KEYS if isinstance(tags, VCommentDict)
            else MP4_KEYS if isinstance(tags, MP4Tags)
            else APE_KEYS
        )
        values = tags.get(keys[field]) if keys[field] in tags else None
    return next((text for text in _strings(values) if text), None)


def _set(tags, field, value):
    """Replaces a text field; None removes it."""
    if isinstance(tags, id3.ID3):
        frame = ID3_KEYS[field]
        tags.delall(frame)
        if value is not None:
            extra = {"lang": "eng", "desc": ""} if frame in ("COMM", "USLT") else {}
            tags.add(getattr(id3, frame)(encoding=3, text=value, **extra))
        return
    if isinstance(tags, VCommentDict):
        key = VORBIS_KEYS[field]
    elif isinstance(tags, MP4Tags):
        key = MP4_KEYS[field]
    else:
        key = APE_KEYS[field]
    if value is not None:
        tags[key] = value if isinstance(tags, APEv2) else [value]
    elif key in tags:
        del tags[key]
    if field == "lyrics" and isinstance(tags, VCommentDict) and "UNSYNCEDLYRICS" in tags:
        del tags["UNSYNCEDLYRICS"]


def _set_position(tags, kind, number, total):
    """Writes the "track" or "disc" number with an optional total."""
    if isinstance(tags, VCommentDict):
        tags[f"{kind.upper()}NUMBER"] = [str(number)]
        if total:
            tags[f"{kind.upper()}TOTAL"] = [str(total)]
    elif isinstance(tags, MP4Tags):
        tags["trkn" if kind == "track" else "disk"] = [(number, total or 0)]
    else:
        text = f"{number}/{total}" if total else str(number)
        if isinstance(tags, id3.ID3):
            frame = id3.TRCK if kind == "track" else id3.TPOS
            tags.setall(frame.__name__, [frame(encoding=3, text=text)])
        else:
            tags["Track" if kind == "track" else "Disc"] = text


def image_mime_type(data):
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith(b"\x89PNG"):
        return "image/png"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


def _set_front_cover(audio, data):
    mime = image_mime_type(data)
    if mime is None:
        return
    tags = audio.tags
    front = id3.PictureType.COVER_FRONT
    if isinstance(tags, id3.ID3):
        others = [frame for frame in tags.getall("APIC") if frame.type != front]
        cover = id3.APIC(encoding=3, mime=mime, type=front, desc="", data=data)
        tags.setall("APIC", [*others, cover])
    elif isinstance(tags, MP4Tags):
        formats = {"image/jpeg": MP4Cover.FORMAT_JPEG, "image/png": MP4Cover.FORMAT_PNG}
        if mime in formats:
            tags["covr"] = [MP4Cover(data, imageformat=formats[mime])]
    elif isinstance(tags, VCommentDict):
        picture = Picture()
        picture.type, picture.mime, picture.data = front, mime, data
        if isinstance(audio, FLAC):
            others = [other for other in audio.pictures if other.type != front]
            audio.clear_pictures()
            for item in (*others, picture):
                audio.add_picture(item)
        else:
            others = [
                block for block in tags.get("METADATA_BLOCK_PICTURE", [])
                if Picture(base64.b64decode(block)).type != front
            ]
            encoded = base64.b64encode(picture.write()).decode("ascii")
            tags["METADATA_BLOCK_PICTURE"] = [*others, encoded]


def write_tags(path, *, title, artist, album_artist, album, track, disc, date, comment,
               lyrics=None, clear_lyrics=False, cover=None):
    """Tags a file; `track` and `disc` are (number, total or None)."""
    audio = _open_writable(path)
    tags = audio.tags
    fields = {"title": title, "artist": artist, "album_artist": album_artist, "album": album,
              "date": date, "comment": comment, "lyrics": lyrics}
    for field, value in fields.items():
        if value is not None or (field == "lyrics" and clear_lyrics):
            _set(tags, field, value)
    _set_position(tags, "track", *track)
    _set_position(tags, "disc", *disc)
    if cover:
        _set_front_cover(audio, cover)
    _save(audio, path)


def write_lyrics_tag(path, lyrics):
    audio = _open_writable(path)
    _set(audio.tags, "lyrics", lyrics)
    _save(audio, path)


def remove_lyrics_tag(path):
    if _open(path).tags is None:
        return
    write_lyrics_tag(path, None)


def _tagged_video_id(tags, path):
    if tags is not None:
        comment = _get(tags, "comment")
        found = extract_video_id(comment) if comment else None
        if found:
            return found
        if isinstance(tags, VCommentDict):
            values = [value for key, value in tags if key.upper() != "METADATA_BLOCK_PICTURE"]
        else:
            values = [text for value in tags.values() for text in _strings(value)]
        for text in values:
            if found := extract_video_id(text):
                return found
    match = TRAILING_VIDEO_ID.search(path.stem)
    return match[1] if match else None


def read_existing_id(path):
    try:
        return _tagged_video_id(_open(path).tags, path)
    except YmdError:
        return None


def walk_audio_files(directory, max_depth=None):
    for root, directories, names in os.walk(directory):
        root = Path(root)
        # Files left in ymd's staging directories are not part of the library yet.
        directories[:] = sorted(d for d in directories if not d.startswith(".ymd-resume-"))
        if max_depth is not None and len(root.relative_to(directory).parts) + 1 >= max_depth:
            directories.clear()
        for name in sorted(names):
            path = root / name
            if is_library_audio_file(path) and path.is_file() and not path.is_symlink():
                yield path


def scan_existing_ids(directory, max_depth=4):
    """Maps the YouTube video id of each track below `directory` to its path."""
    found = {}
    for path in walk_audio_files(directory, max_depth):
        if video_id := read_existing_id(path):
            found.setdefault(video_id, path)
    return found


def read_audio_meta(path):
    audio = _open(path)
    tags = audio.tags

    def text(field):
        return _get(tags, field) if tags is not None else None

    return AudioMeta(
        title=text("title") or path.stem,
        artist=text("artist") or "Unknown Artist",
        album=text("album"),
        duration=int(getattr(audio.info, "length", 0)),
        video_id=_tagged_video_id(tags, path),
    )


# --- files -----------------------------------------------------------------


def _ffmpeg(*args):
    try:
        result = subprocess.run(
            ["ffmpeg", "-nostdin", "-v", "error", "-y", *map(str, args)],
            capture_output=True, text=True, errors="replace",
        )
    except OSError as error:
        raise YmdError(f"could not run ffmpeg: {error}") from error
    return result.returncode, result.stderr.strip()


def prepare_audio_file(path, acodec):
    """Remuxes YouTube's webm/opus into Ogg Opus. Other supported containers are
    kept as they are; unknown audio goes into Matroska."""
    extension = path.suffix[1:].lower()
    if extension in LIBRARY_AUDIO_EXTENSIONS:
        return path
    targets = ["mka"]
    if extension == "webm" or (acodec or "").lower() == "opus":
        targets.insert(0, "opus")
    for target in targets:
        output = path.with_suffix(f".{target}")
        status, detail = _ffmpeg("-i", path, "-vn", "-c:a", "copy", output)
        if status == 0 and not detail:
            path.unlink(missing_ok=True)
            return output
        output.unlink(missing_ok=True)
    raise YmdError(f"could not remux {path} into a supported container: {detail or 'ffmpeg failed'}")


def download_cover(url, destination):
    """Saves a cover as JPEG, converting it when needed."""
    try:
        response = http.get(url)
    except requests.RequestException as error:
        raise YmdError(f"could not download cover {url}: {error}") from error
    if not response.ok:
        raise YmdError(f"cover request returned HTTP {response.status_code}")
    data = response.content
    mime = image_mime_type(data)
    if mime is None:
        raise YmdError(f"cover {url} is not a supported image")
    temp = destination.with_suffix(".tmp-cover.jpg")
    source = destination.with_suffix(f".tmp-source.{mime.removeprefix('image/')}")
    try:
        if mime == "image/jpeg":
            temp.write_bytes(data)
        else:
            source.write_bytes(data)
            status, detail = _ffmpeg("-i", source, "-q:v", "2", temp)
            if status != 0:
                raise YmdError(f"ffmpeg could not convert cover {url} to JPEG: {detail}")
        temp.replace(destination)
    finally:
        temp.unlink(missing_ok=True)
        source.unlink(missing_ok=True)


def move_file(source, destination):
    destination.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(source, destination)
