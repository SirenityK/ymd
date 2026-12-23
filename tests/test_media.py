import json
import subprocess

import pytest

from ymd import media
from ymd.ytdlp import scan_staged_tracks

VIDEO_ID = "dQw4w9WgXcQ"
JPEG = b"\xff\xd8\xff\xe0" + b"\0" * 64


@pytest.fixture(params=["opus", "ogg", "flac", "m4a", "mp3", "wav", "aiff", "wv"])
def audio_file(request, tmp_path):
    path = tmp_path / f"track.{request.param}"
    codec = ["-c:a", "libvorbis"] if request.param == "ogg" else []
    subprocess.run(
        ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "sine=duration=2", *codec, str(path)],
        check=True,
    )
    return path


def tag(path, **overrides):
    values = dict(
        title="Title", artist="Artist", album_artist="Album Artist", album="Album",
        track=(3, 12), disc=(1, 1), date="2024-01-31",
        comment=f"https://music.youtube.com/watch?v={VIDEO_ID}", lyrics="[00:01.00] line",
        cover=JPEG,
    )
    media.write_tags(path, **{**values, **overrides})


def lyrics_of(path):
    return media._get(media._open(path).tags, "lyrics")


def test_tags_round_trip(audio_file):
    tag(audio_file)
    assert media.read_audio_meta(audio_file) == media.AudioMeta(
        "Title", "Artist", "Album", 2, VIDEO_ID
    )
    assert media.scan_existing_ids(audio_file.parent) == {VIDEO_ID: audio_file}
    assert lyrics_of(audio_file) == "[00:01.00] line"
    media.write_lyrics_tag(audio_file, "new")
    assert lyrics_of(audio_file) == "new"
    media.remove_lyrics_tag(audio_file)
    assert lyrics_of(audio_file) is None


def test_retagging_keeps_or_clears_lyrics(audio_file):
    tag(audio_file)
    tag(audio_file, lyrics=None)
    assert lyrics_of(audio_file) == "[00:01.00] line"
    tag(audio_file, lyrics=None, clear_lyrics=True)
    assert lyrics_of(audio_file) is None


def test_video_id_from_file_name(audio_file):
    renamed = audio_file.rename(audio_file.with_stem(f"Song [{VIDEO_ID}]"))
    assert media.read_existing_id(renamed) == VIDEO_ID


def test_staged_tracks_must_be_complete(tmp_path):
    def stage(name, size, **info):
        (tmp_path / name).write_bytes(b"x" * size)
        video_id = name.split(".")[0]
        (tmp_path / f"{video_id}.info.json").write_text(json.dumps({"id": video_id, **info}))

    stage("whole.webm", 100, filesize=100, playlist_index=2)
    stage("short.webm", 99, filesize=100, playlist_index=1)
    stage("fixed.m4a", 1_000_100, filesize=1_000_000)
    stage("partial.m4a", 500_000, filesize=1_000_000)
    stage("empty.webm", 0)
    (tmp_path / "noaudio.info.json").write_text('{"id": "noaudio"}')
    tracks = scan_staged_tracks(tmp_path)
    assert [track.id for track in tracks][:2] == ["short", "whole"]
    assert {track.id for track in tracks if track.is_complete()} == {"whole", "fixed"}
