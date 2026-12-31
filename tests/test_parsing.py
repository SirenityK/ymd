import pytest

from ymd import YmdError, ytmusic
from ymd.cli import parse_args
from ymd.download import (
    Downloader, fnv1a64, infer_flat_artist, path_after, query_parameter, release_type_allowed, youtube_handle,
)
from ymd.lyrics import (
    LyricsQuery, LyricsResult, format_lrc, is_instrumental_title, synced_timing, title_candidates,
    ttml_to_lrc,
)
from ymd.media import best_thumbnail, clean_playlist_title, format_release_date, sanitize_component
from ymd.ytdlp import parse_flat_playlist


def watch(video_id):
    return f"https://www.youtube.com/watch?v={video_id}"


def test_flattens_nested_playlists():
    flat = parse_flat_playlist({
        "title": "Olivia Rodrigo", "channel": "Olivia Rodrigo", "playlist_count": 3,
        "entries": [
            {"id": "UC1", "title": "Videos", "channel": "Olivia Rodrigo", "entries": [
                {"id": "vid1", "title": "One", "url": watch("vid1")},
                {"id": "vid2", "title": "Two", "url": watch("vid2")},
            ]},
            {"id": "UC1", "title": "Live", "entries": []},
            {"id": "UC1", "title": "Shorts", "entries": [
                {"id": "sh1", "title": "Short", "url": "https://www.youtube.com/shorts/sh1"},
            ]},
        ],
    })
    assert flat.nested
    assert flat.playlist_count == 3
    assert [entry.id for entry in flat.entries] == ["vid1", "vid2", "sh1"]
    assert [entry.index for entry in flat.entries] == [1, 2, 3]
    assert flat.entries[2].url == "https://www.youtube.com/shorts/sh1"
    assert infer_flat_artist(flat) == "Olivia Rodrigo"


def test_parses_regular_flat_playlist():
    flat = parse_flat_playlist({
        "title": "Some Playlist", "playlist_count": 3,
        "entries": [
            {"id": "vid1", "title": "One", "url": watch("vid1")},
            None,
            {"id": "vid2", "title": "[Deleted video]", "url": watch("vid2")},
        ],
    })
    assert not flat.nested
    assert flat.total_tracks == 3
    assert [(entry.index, entry.title) for entry in flat.entries] == [(1, "One"), (3, None)]


def test_empty_playlist_is_an_error():
    with pytest.raises(YmdError):
        parse_flat_playlist({"entries": []})


def test_discography_releases(monkeypatch):
    monkeypatch.setattr(ytmusic, "discography", lambda channel_id: ("Ado", [
        {"title": "Odo", "type": "Single", "year": "2021", "playlistId": "OLAK5uy_a", "browseId": "MPREb_a"},
        {"title": "Zanmu", "type": "Album", "year": "2024", "playlistId": None, "browseId": "MPREb_b"},
        {"title": "Untyped", "browseId": "MPREb_c"},
    ]))
    downloader = Downloader(parse_args(["download", "--release-types", "single,album"]))
    single, album = downloader.classify_input("https://music.youtube.com/channel/UCado")
    assert (single.dedupe_key, single.artist, single.year) == ("playlist:OLAK5uy_a", "Ado", 2021)
    assert album.source_url == "https://music.youtube.com/browse/MPREb_b"


def test_ytmusicapi_parser_errors_are_reported(monkeypatch):
    class Broken:
        def get_artist_albums(self, *args, **kwargs):
            raise KeyError("contents")

    monkeypatch.setattr(ytmusic._local, "client", Broken(), raising=False)
    with pytest.raises(YmdError, match="KeyError"):
        ytmusic.discography("UCado")


def test_cleans_playlist_titles():
    assert clean_playlist_title("Album - Zanmu") == "Zanmu"
    assert clean_playlist_title("Single - La Gata Bajo La Lluvia") == "La Gata Bajo La Lluvia"
    assert clean_playlist_title("My Playlist") == "My Playlist"


def test_converts_ttml_lines_to_lrc():
    lrc = ttml_to_lrc("""<tt><body><div>
<p begin="00:00:01.500">First <span>line</span></p>
<p begin="00:00:03.000">Second &amp; line<br/>continued</p>
</div></body></tt>""")
    assert lrc == "[00:01.50] First line\n[00:03.00] Second & line continued"


def test_builds_title_candidates():
    assert title_candidates("レディメイド - Readymade") == [
        "レディメイド - Readymade", "レディメイド", "Readymade",
    ]


def test_detects_instrumentals():
    assert is_instrumental_title("Shoka (Instrumental)")
    assert is_instrumental_title("Song (Off Vocal)")
    assert not is_instrumental_title("Pretty Song")
    assert not is_instrumental_title("Odo")


def test_detects_synthetic_timestamps():
    synthetic = "[00:00.00] a\n[00:01.00] b\n[00:02.00] c\n[00:03.00] d\n[00:04.00] e"
    assert synced_timing(synthetic)[2]
    real = "[00:00.00] a\n[00:06.28] b\n[00:12.40] c\n[00:18.50] d"
    assert synced_timing(real) == (18.5, 4, False)


def test_format_lrc_adds_only_missing_headers():
    query = LyricsQuery("id", "Song", "Artist", "Album", 125)
    text = format_lrc(query, LyricsResult("[ti:Other]\r\n[00:01.00] a", True, "lrclib"))
    assert text == "[ar:Artist]\n[al:Album]\n[length:02:05]\n\n[ti:Other]\n[00:01.00] a\n"


def test_extracts_query_parameters():
    url = "https://music.youtube.com/playlist?list=OLAK5uy_abc&si=xyz"
    assert query_parameter(url, "list") == "OLAK5uy_abc"
    assert query_parameter(url, "si") == "xyz"
    assert query_parameter(url, "v") is None


def test_extracts_browse_ids():
    url = "https://music.youtube.com/browse/MPADUC5DHwv9N4OQ9AWtKr8YSefw?si=x"
    assert path_after(url, "/browse/MPAD") == "UC5DHwv9N4OQ9AWtKr8YSefw"
    assert path_after(url, "/channel/UC") is None


def test_release_types_match():
    assert release_type_allowed("Single", ["single"])
    assert release_type_allowed("Live", ["other"])
    assert release_type_allowed(None, ["other"])
    assert release_type_allowed("Album", [])
    assert not release_type_allowed("Album", ["single"])


@pytest.mark.parametrize(("url", "handle"), [
    ("https://music.youtube.com/@OliviaRodrigo", "OliviaRodrigo"),
    ("https://music.youtube.com/@OliviaRodrigo?si=abc", "OliviaRodrigo"),
    ("https://www.youtube.com/@OliviaRodrigo/", "OliviaRodrigo"),
    ("https://www.youtube.com/@OliviaRodrigo/videos", None),
    ("https://music.youtube.com/playlist?list=OLAK5uy_abc", None),
    ("https://example.com/@OliviaRodrigo", None),
])
def test_extracts_youtube_handles(url, handle):
    assert youtube_handle(url) == handle


def test_staging_hash_is_stable():
    assert fnv1a64(b"") == 0xCBF29CE484222325
    assert fnv1a64(b"a") == 0xAF63DC4C8601EC8C


def test_sanitizes_names():
    assert sanitize_component("AC/DC\n live ...") == "AC／DC live"
    assert sanitize_component("...") == "Unknown"
    assert len(sanitize_component("あ" * 100).encode()) == 180


def test_release_dates():
    assert format_release_date("20240131", None) == "2024-01-31"
    assert format_release_date("2024-01-31T00:00", None) == "2024-01-31"
    assert format_release_date(None, 1999) == "1999"
    assert format_release_date(None, None) is None


def test_prefers_square_thumbnails():
    square = {"url": "https://lh3.googleusercontent.com/x=w60-h60-l90-rj", "width": 60, "height": 60}
    wide = {"url": "https://i.ytimg.com/wide.jpg", "width": 1280, "height": 720}
    assert best_thumbnail([wide, square]) == (
        "https://lh3.googleusercontent.com/x=w1200-h1200-l90-rj"
    )
    assert best_thumbnail([wide]) == wide["url"]
    assert best_thumbnail([]) is None


def test_merge_editions():
    def release(id, title, tracks, explicit=False, type="Album"):
        return {"browseId": id, "title": title, "tracks": tracks, "isExplicit": explicit, "type": type}

    listed = [release("a", "Cry Baby", 13), release("k", "K-12", 13), release("v", "VOID", 1)]
    hidden = [
        release("clean", "Cry Baby (Deluxe Edition)", 16),
        release("explicit", "Cry Baby (Deluxe Edition)", 16, True),
        release("k2", "K-12", 13),
        release("v3", "VOID", 3),
    ]
    merged = ytmusic.merge_editions(listed, hidden)
    assert [item["browseId"] for item in merged] == ["a", "k", "v3", "explicit"]
