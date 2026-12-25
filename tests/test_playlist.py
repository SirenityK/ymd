"""User playlists: song matching, track choices and the .m3u8 file."""

import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest
from prompt_toolkit.application import create_app_session
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output import DummyOutput

from ymd import YmdError, download, playlist, ytdlp, ytmusic
from ymd.cli import parse_args
from ymd.download import Choice, Downloader, Summary
from ymd.media import AudioMeta, release_artist_from_info, walk_audio_files
from ymd.playlist import playlist_path, read_earlier, render_m3u, write_playlist
from ymd.ytdlp import FlatEntry, FlatPlaylist
from ymd.ytmusic import Match, Track, find_song, match_song, song_query

SOURCE = "https://music.youtube.com/playlist?list=PLmix"


def result(video_id, title, *artists, **extra):
    return {"videoId": video_id, "title": title, "artists": [{"name": a} for a in artists], **extra}


# --- song matching ---------------------------------------------------------


def test_builds_song_queries_from_videos():
    assert song_query("Vacations - Telephones (Official Video)", "VACATIONS") == (
        "Telephones", "VACATIONS"
    )
    assert song_query("Resonance", "Home - Topic") == ("Resonance", "Home")
    assert song_query("Hello [Lyrics]", "AdeleVEVO") == ("Hello", "Adele")
    for title in ("Dark Beach (Slowed)", "Kill Me Fast (Official Live Video)", "X [Official Remix]"):
        assert song_query(title, "x")[0] == title


def test_picks_only_the_exact_song():
    results = [
        result("slow", "Dark Beach (Slowed)", "Pastel Ghost"),
        result("cover", "Dark Beach", "Someone Else"),
        result("song", "Dark Beach", "Pastel Ghost"),
    ]
    assert find_song(results, "Dark Beach", "PASTEL GHOST")["videoId"] == "song"
    assert find_song(results, "Hey Kids", "Molina") is None
    assert find_song(results, "Dark Beach", "") is None
    featured = [result("feat", "Hey Kids (feat. Late Verlane)", "Molina")]
    assert find_song(featured, "Hey Kids", "Molina")["videoId"] == "feat"
    uncredited = {"videoId": "x", "title": "Money"}
    results = [uncredited, result("song", "Money", "The Drums")]
    assert find_song(results, "Money", "The Drums")["videoId"] == "song"


@pytest.fixture
def client(monkeypatch):
    fake = SimpleNamespace(watch=None, results=[], queries=[], error="No content returned by the server.")

    def get_watch_playlist(video_id, limit):
        if fake.watch is None:
            raise ytmusic.YTMusicServerError(fake.error)
        return {"tracks": [fake.watch]}

    def search(query, filter):
        fake.queries.append((query, filter))
        return fake.results

    fake.get_watch_playlist, fake.search = get_watch_playlist, search
    monkeypatch.setattr(ytmusic._local, "client", fake, raising=False)
    return fake


def test_a_song_is_its_own_match(client):
    client.watch = result("v", "Money", "The Drums", videoType="MUSIC_VIDEO_TYPE_ATV", length="3:53")
    assert match_song("v").song == Track("v", "Money", "The Drums", "3:53")
    assert client.queries == []


def test_a_video_is_searched_for(client):
    client.watch = result("v", "Money", "The Drums", videoType="MUSIC_VIDEO_TYPE_OMV")
    client.results = [result("song", "Money", "The Drums", duration="3:53")]
    match = match_song("v")
    assert (match.listed.id, match.song.id) == ("v", "song")
    assert client.queries == [("The Drums Money", "songs")]


@pytest.mark.parametrize("watch", [
    None, result("other", "Acid Rain", "Lorn", videoType="MUSIC_VIDEO_TYPE_ATV"),
])
def test_a_dead_id_never_becomes_an_unrelated_song(client, watch):
    client.watch = watch
    assert match_song("dead") == Match(None, None)
    client.results = [result("song", "Dark Beach", "Pastel Ghost")]
    match = match_song("dead", "Dark Beach", "Pastel Ghost - Topic")
    assert (match.listed, match.song.id) == (None, "song")


def test_a_server_error_is_not_a_dead_id(client):
    client.error = "Server returned HTTP 429: Too Many Requests."
    with pytest.raises(YmdError, match="429"):
        match_song("v", "Money", "The Drums")
    assert client.queries == []


# --- downloads -------------------------------------------------------------


def test_only_user_playlists_are_split(monkeypatch):
    downloader = Downloader(parse_args(["download"]))

    def split(url):
        [release] = downloader.classify_input(url)
        return release.user_playlist

    assert split(SOURCE)
    assert not split("https://music.youtube.com/playlist?list=OLAK5uy_abc")
    assert not split("https://music.youtube.com/browse/MPREb_abc")
    monkeypatch.setattr(ytmusic, "discography", lambda _: ("Ado", [{"title": "A", "playlistId": "PLx"}]))
    assert not split("https://music.youtube.com/channel/UCado")


def test_artist_folder_is_the_first_credited_artist():
    info = {"artists": ["A", "B"], "creator": "A, B", "channel": "A - Topic"}
    assert release_artist_from_info(info, "?") == "A"
    assert release_artist_from_info({**info, "album_artist": "Various"}, "?") == "Various"
    assert release_artist_from_info({"artists": [], "channel": "A - Topic"}, "?") == "A"


MATCHES = {
    "song": Match(Track("song", "Song"), Track("song", "Song")),
    "video": Match(Track("video", "Video"), Track("match", "Match")),
    "fanup": Match(Track("fanup", "Upload"), None, [Track("cand1", "One"), Track("cand2", "Two")]),
    "dead": Match(None, None),
}


@pytest.fixture
def mix(monkeypatch, tmp_path):
    """Runs a download of a playlist with one entry per MATCHES; returns what was filed."""
    entries = [FlatEntry(i, video_id, video_id.title()) for i, video_id in enumerate(MATCHES, 1)]
    monkeypatch.setattr(ytdlp, "resolve_flat", lambda *_: FlatPlaylist("Deep", entries))
    monkeypatch.setattr(ytmusic, "match_song", lambda video_id, *_: MATCHES[video_id])

    def run(*argv, broken=()):
        filed = []

        def process_release(self, release, progress, flat=None):
            ids = [e.id for e in flat.entries] if flat else [release.source_url.rpartition("=")[2]]
            filed.extend(ids)
            if set(ids) & set(broken):
                raise RuntimeError("boom")
            for video_id in ids:
                self.files[video_id] = tmp_path / f"A/B/{video_id}.opus"
            return Summary(downloaded=len(ids))

        monkeypatch.setattr(Downloader, "process_release", process_release)
        run.error = None
        try:
            Downloader(parse_args(["download", SOURCE, "-o", str(tmp_path), *argv])).run()
        except YmdError as error:
            run.error = str(error)
        return filed

    run.file = tmp_path / "Playlists/Deep.m3u8"
    return run


def test_songs_replace_videos_and_failures_do_not_stop_the_rest(mix):
    assert mix(broken=["song"]) == ["song", "match"]
    assert mix.error == "completed with 3 failed item(s)"
    assert mix.file.read_text().splitlines()[3:] == [
        "# missing: Song (https://music.youtube.com/watch?v=song)",
        "#YMD-FROM:video", "#YMD-FOUND:match", "#EXTINF:-1,Video", "../A/B/match.opus",
        "# missing: Fanup (https://music.youtube.com/watch?v=fanup)",
        "# missing: Dead (https://music.youtube.com/watch?v=dead)",
    ]


def test_upload_source_takes_the_listed_ids(mix):
    assert mix("--source", "upload") == list(MATCHES)


def test_dry_run_and_album_write_no_playlist_file(mix):
    mix("--dry-run")
    assert mix("--album", "Mine") == ["song", "match"]
    assert not mix.file.parent.exists()


def test_library_songs_are_not_downloaded_again(mix, monkeypatch, tmp_path):
    monkeypatch.setattr(
        download, "scan_existing_ids", lambda *_, **__: {"match": tmp_path / "Old/Place/x.opus"}
    )
    assert mix() == ["song"]
    assert "../Old/Place/x.opus" in mix.file.read_text()
    assert mix("--force") == ["song", "match"]


def test_hand_picks_survive_a_rerun(mix, monkeypatch):
    def pick(choices):
        assert [(c.entry.id, c.id) for c in choices] == [("video", "match"), ("fanup", None)]
        return [None, "cand2"]

    monkeypatch.setattr(download, "pick_tracks", pick)
    assert mix("-i") == ["song", "cand2"]
    assert "#YMD-FROM:fanup\n#YMD-PICKED:cand2\n#EXTINF:-1,Fanup\n" in mix.file.read_text()
    assert "# skipped: Video" in mix.file.read_text()
    assert mix() == ["song", "cand2"]

    def keep(choices):
        assert [choice.id for choice in choices] == [None, "cand2"]
        return [choice.id for choice in choices]

    monkeypatch.setattr(download, "pick_tracks", keep)
    assert mix("-i") == ["song", "cand2"]


def test_picking_the_default_is_a_pick_too(mix, monkeypatch):
    monkeypatch.setattr(download, "pick_tracks", lambda choices: [c.entry.id for c in choices])
    assert mix("-i", "--source", "upload") == list(MATCHES)
    assert mix() == ["song", "video", "fanup"]


def test_a_failed_lookup_keeps_the_song_found_earlier(mix, monkeypatch):
    mix()

    def fail(*_):
        raise YmdError("HTTP 429")

    monkeypatch.setattr(ytmusic, "match_song", fail)
    assert mix() == ["song", "match"]
    assert "../A/B/match.opus" in mix.file.read_text()
    assert mix("--source", "upload") == list(MATCHES)


def test_direct_links_fall_back_to_the_upload(mix, monkeypatch):
    ids = {"video_video": MATCHES["video"], "fanup_fanup": MATCHES["fanup"]}
    monkeypatch.setattr(ytmusic, "match_song", lambda video_id, *_: ids[video_id])
    filed = []
    monkeypatch.setattr(Downloader, "process_release", lambda self, release, progress: (
        filed.append(release.source_url.rpartition("=")[2]) or Summary()
    ))
    urls = [f"https://music.youtube.com/watch?v={video_id}" for video_id in ids]
    Downloader(parse_args(["download", *urls, "-o", str(mix.file.parent)])).run()
    assert filed == ["match", "fanup_fanup"]


def test_picker_switches_between_options(monkeypatch):
    monkeypatch.setattr(download, "require_terminal", lambda: None)
    choices = [
        Choice(FlatEntry(1, "a"), "s", options=[
            ("song", Track("s", "S")), ("upload", Track("a", "A")), ("skip", None),
        ]),
        Choice(FlatEntry(2, "b"), None, options=[
            ("search result", Track("c", "C")), ("upload", Track("b", "B")), ("skip", None),
        ]),
    ]
    right, left, down = "\x1b[C", "\x1b[D", "\x1b[B"

    def pick(keys):
        with create_pipe_input() as pipe, create_app_session(input=pipe, output=DummyOutput()):
            pipe.send_text(keys)
            return download.pick_tracks(choices)

    assert pick("\r") == ["s", None]
    assert pick(f"{right}{down}{left}\r") == ["a", "b"]
    assert pick(f"{down}{right}\r") == ["s", "c"]
    with pytest.raises(KeyboardInterrupt):
        pick("\x03")


# --- playlist file ---------------------------------------------------------


def test_m3u_lists_tracks_in_order_and_notes_missing_ones(monkeypatch, tmp_path):
    monkeypatch.setattr(
        "ymd.playlist.read_audio_meta", lambda _: AudioMeta("Money", "The Drums", None, 233, None)
    )
    choices = [Choice(FlatEntry(1, "gone", "Dark Beach"), None), Choice(FlatEntry(2, "here"), "here")]
    files = {"here": tmp_path / "The Drums/Portamento/01 - Money.opus"}
    assert render_m3u(tmp_path, "Mix", "url", choices, files) == (
        "#EXTM3U\n#PLAYLIST:Mix\n# source: url\n"
        "# missing: Dark Beach (https://music.youtube.com/watch?v=gone)\n"
        "#YMD-FROM:here\n#YMD-FOUND:here\n#EXTINF:233,The Drums - Money\n../The Drums/Portamento/01 - Money.opus\n"
    )


def test_playlists_with_the_same_name_get_their_own_file(tmp_path):
    first, second = (f"https://music.youtube.com/playlist?list={i}" for i in ("PLa", "PLab"))
    write_playlist(tmp_path, "Deep", second, [], {})
    assert playlist_path(tmp_path, "Deep", second).name == "Deep.m3u8"
    assert playlist_path(tmp_path, "Deep", first).name == "Deep [PLa].m3u8"
    assert read_earlier(tmp_path / "none.m3u8") == {}


def test_parallel_playlists_with_the_same_name_keep_both_files(monkeypatch, tmp_path):
    def slow_path(*args):
        path = playlist_path(*args)
        time.sleep(0.05)
        return path

    monkeypatch.setattr(playlist, "playlist_path", slow_path)
    sources = [f"https://music.youtube.com/playlist?list={i}" for i in ("PLa", "PLb")]
    with ThreadPoolExecutor(2) as pool:
        list(pool.map(lambda source: write_playlist(tmp_path, "Deep", source, [], {}), sources))
    assert len(list((tmp_path / "Playlists").iterdir())) == 2


def test_staging_directories_are_not_library_files(tmp_path):
    for folder in (".ymd-resume-0", "A"):
        (tmp_path / folder).mkdir()
        (tmp_path / folder / "x.opus").touch()
    assert list(walk_audio_files(tmp_path)) == [tmp_path / "A/x.opus"]
