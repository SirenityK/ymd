"""The `ymd download` command."""

import re
import shutil
import sys
import threading
import traceback
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, fields, replace

from ymd import YmdError, lyrics, ytdlp, ytmusic
from ymd.media import (
    best_thumbnail, clean_playlist_title, download_cover, extract_video_id, format_release_date,
    info_cover_url, move_file, prepare_audio_file, read_existing_id, release_artist_from_info, sanitize_component,
    scan_existing_ids, strip_topic, track_artist_from_info, write_tags,
)
from ymd.playlist import playlist_path, read_earlier, write_playlist


@dataclass
class Release:
    source_url: str
    dedupe_key: str
    title: str | None = None
    artist: str | None = None
    year: int | None = None
    release_type: str | None = None
    cover_url: str | None = None
    direct_video: bool = False
    user_playlist: bool = False  # a mix of unrelated tracks, not an album

    @property
    def label(self):
        return self.title or self.artist or self.source_url


@dataclass
class Summary:
    releases: int = 0
    downloaded: int = 0
    skipped: int = 0
    failed: int = 0
    lyrics: int = 0
    without_lyrics: int = 0

    def add(self, other):
        for item in fields(self):
            setattr(self, item.name, getattr(self, item.name) + getattr(other, item.name))


@dataclass
class Choice:
    """What to download for a video link or an entry of a user playlist."""

    entry: ytdlp.FlatEntry
    id: str | None  # None: nothing
    picked: bool = False  # by hand, now or in an earlier run
    reason: str = "no matching song on YouTube Music"  # why id is None
    options: list = field(default_factory=list)  # (label, Track or None) to pick from with -i


@dataclass
class Target:
    """Where a release goes and the tags its tracks share."""

    artist: str
    album: str
    year: int | None
    directory: object
    existing: dict
    track_total: int
    multi_disc: bool = False
    cover: bytes | None = None


class Downloader:
    def __init__(self, args):
        self.args = args
        self.files = {}  # video id -> library file; only filled for user playlists
        self.video_locks = defaultdict(threading.Lock)

    def run(self):
        args = self.args
        urls = collect_urls(args)
        if not urls:
            raise YmdError("no URLs were provided (pass URLs or use --from-file)")
        args.library.mkdir(parents=True, exist_ok=True)

        unique = {}
        for url in urls:
            for release in self.classify_input(url):
                unique.setdefault(release.dedupe_key, release)
        releases = list(unique.values())
        if not releases:
            raise YmdError("the supplied URLs produced no downloadable releases")
        picks_tracks = args.interactive and any(r.direct_video or r.user_playlist for r in releases)
        if args.interactive and not (picks_tracks and len(releases) == 1):
            releases = pick_releases(releases)
            if not releases:
                print("Nothing selected.")
                return
        print(f"Resolved {len(releases)} unique release(s) from {len(urls)} input URL(s).")
        if any(release.user_playlist for release in releases):
            self.files = scan_existing_ids(args.library, max_depth=None)

        def job(numbered):
            position, release = numbered
            progress = f"[{position}/{len(releases)}]"
            try:
                return self.process(release, progress)
            except Exception as error:  # one bad release must not stop the others
                print(f"{progress} failed: {release.label}\n  {error}", file=sys.stderr)
                if args.verbose and not isinstance(error, YmdError):
                    traceback.print_exc()
                return Summary(failed=1)

        summary = Summary()
        # Picking tracks needs the terminal for itself.
        if args.jobs == 1 or len(releases) == 1 or picks_tracks:
            for numbered in enumerate(releases, 1):
                summary.add(job(numbered))
        else:
            pool = ThreadPoolExecutor(min(args.jobs, len(releases)))
            for stats in pool.map(job, enumerate(releases, 1)):
                summary.add(stats)
            pool.shutdown()
        summary.releases = len(releases)
        print(
            f"\nDone: {summary.releases} release(s), {summary.downloaded} downloaded, "
            f"{summary.skipped} skipped, {summary.lyrics} lyrics, "
            f"{summary.without_lyrics} without lyrics, {summary.failed} failed."
        )
        if summary.failed:
            raise YmdError(f"completed with {summary.failed} failed item(s)")

    # --- input URLs --------------------------------------------------------

    def classify_input(self, url):
        if channel_id := path_after(url, "/browse/MPAD"):
            return self.discography_releases(channel_id)
        if channel_id := path_after(url, "/channel/UC") or path_after(url, "/browse/UC"):
            return self.discography_releases(f"UC{channel_id}")
        if handle := youtube_handle(url):
            return self.discography_releases(ytdlp.channel_id(f"https://www.youtube.com/@{handle}"))
        if playlist_id := query_parameter(url, "list"):
            release = playlist_release(playlist_id)
            release.user_playlist = not playlist_id.startswith("OLAK5uy_")
            return [release]
        if video_id := extract_video_id(url):
            return [Release(url, f"video:{video_id}", direct_video=True)]
        if browse_id := path_after(url, "/browse/"):
            return [Release(url, f"browse:{browse_id}")]
        if url.startswith(("http://", "https://")):
            return [Release(url, f"url:{url}")]
        raise YmdError(f"unsupported URL: {url}")

    def discography_releases(self, channel_id):
        artist, items = ytmusic.discography(channel_id)
        releases = []
        for item in items:
            if not release_type_allowed(item.get("type"), self.args.release_types):
                continue
            if item.get("playlistId"):
                release = playlist_release(item["playlistId"])
            else:
                browse_id = item["browseId"]
                release = Release(
                    f"https://music.youtube.com/browse/{browse_id}", f"browse:{browse_id}"
                )
            release.title, release.artist = item["title"], artist
            release.year = int(item["year"]) if item.get("year") else None
            release.release_type = item.get("type")
            release.cover_url = best_thumbnail(item.get("thumbnails"))
            releases.append(release)
        return releases

    # --- songs behind videos -----------------------------------------------

    def process(self, release, progress):
        """Settles which songs to download, then files them."""
        if release.direct_video:
            return self.process_video(release, progress)
        if release.user_playlist:
            return self.process_user_playlist(release, progress)
        return self.process_release(release, progress)

    def process_video(self, release, progress):
        video_id = extract_video_id(release.source_url)
        [choice] = self.choose([ytdlp.FlatEntry(1, video_id)], {})
        if choice.picked and choice.id is None:
            print(f"{progress} skipped: {release.label}")
            return Summary(skipped=1)
        if choice.id is None:
            print(f"{progress} {choice.reason}; taking the video as it is")
        elif choice.id != video_id:
            print(f"{progress} using the song {choice.id} instead of {video_id}")
            release = video_release(choice.id)
        with self.video_locks[choice.id or video_id]:
            return self.process_release(release, progress)

    def process_user_playlist(self, release, progress):
        args = self.args
        flat = ytdlp.resolve_flat(release.source_url, args.cookies, args.verbose)
        name = clean_playlist_title(flat.title or "Playlist")
        total = len(flat.entries)
        print(f"{progress} {name} ({total} track(s))")
        earlier = read_earlier(playlist_path(args.library, name, release.source_url))
        choices = self.choose(flat.entries, earlier)

        def save():
            if not (args.dry_run or args.album):
                write_playlist(args.library, name, release.source_url, choices, self.files)

        if args.interactive:
            save()  # keeps the picks if the downloads are interrupted
        stats = Summary()
        for number, choice in enumerate(choices, 1):
            step = f"[{number}/{total}]"
            title = choice.entry.title or choice.entry.id
            if choice.id is None and choice.picked:
                stats.skipped += 1
                print(f"{step} skipped: {title}")
            elif choice.id is None:
                stats.failed += 1
                print(f"{step} failed: {title}\n  {choice.reason}", file=sys.stderr)
            else:
                if choice.id != choice.entry.id:
                    print(f"{step} {title}: using {choice.id} instead of {choice.entry.id}")
                if not args.album:
                    stats.add(self.process_entry(choice.id, title, step))
        if args.album:
            entries = [replace(c.entry, id=c.id, url=None) for c in choices if c.id]
            # "nested" makes yt-dlp fetch each entry by its id, not by playlist position.
            flat = replace(flat, entries=entries, nested=True)
            if entries:
                stats.add(self.process_release(release, progress, flat))
        save()
        return stats

    def process_entry(self, video_id, title, step):
        """Files one playlist track under its own artist and album."""
        with self.video_locks[video_id]:
            if video_id in self.files and not self.args.force:
                print(f"{step} {title}: already in the library")
                return Summary(skipped=1)
            try:
                return self.process_release(video_release(video_id), step)
            except Exception as error:  # one bad track must not stop the others
                print(f"{step} failed: {title}\n  {error}", file=sys.stderr)
                if self.args.verbose and not isinstance(error, YmdError):
                    traceback.print_exc()
                return Summary(failed=1)

    def choose(self, entries, earlier):
        """Decides what to download for each entry; `earlier` comes from read_earlier()."""
        pool = ThreadPoolExecutor(4)
        choices = list(pool.map(lambda entry: self.look_up(entry, earlier), entries))
        pool.shutdown()
        offered = [choice for choice in choices if choice.options]
        if offered:
            for choice, picked in zip(offered, pick_tracks(offered)):
                choice.id, choice.picked = picked, True
        return choices

    def look_up(self, entry, earlier):
        interactive, upload = self.args.interactive, self.args.source == "upload"
        earlier = Choice(entry, *earlier[entry.id]) if entry.id in earlier else None
        found = None
        if earlier and not earlier.picked:  # only of use when the lookup fails
            found, earlier = earlier, None
        if earlier and not interactive:
            return earlier
        if not interactive and upload:
            return Choice(entry, entry.id)
        try:
            match = ytmusic.match_song(entry.id, entry.title, entry.channel or entry.uploader)
        except YmdError as error:
            if upload:
                return earlier or Choice(entry, entry.id)
            return earlier or found or Choice(entry, None, reason=str(error))
        song, listed = match.song, match.listed
        choice = Choice(entry, entry.id if upload else song and song.id)
        if not interactive or (song and song.id == entry.id):
            return choice
        if song:
            choice.options.append(("song", song))
        else:
            choice.options += [("search result", track) for track in match.candidates[:5]]
        if listed:
            choice.options.append(("upload", listed))
        if not choice.options:
            return earlier or choice
        if earlier and earlier.id and all(t.id != earlier.id for _, t in choice.options):
            choice.options.insert(0, ("earlier pick", ytmusic.Track(earlier.id, earlier.id)))
        choice.options.append(("skip", None))
        if earlier:
            choice.id = earlier.id
        return choice

    # --- releases ----------------------------------------------------------

    def process_release(self, release, progress, flat=None):
        args = self.args
        if release.direct_video:
            info = ytdlp.resolve_video(release.source_url, args.cookies, args.verbose)
            title = info.get("title") or info["id"]
            artist = args.artist or release_artist_from_info(info, "Unknown Artist")
            album = args.album or (info.get("album") or "").strip() or title
            year = info.get("release_year")
            cover_url = info_cover_url(info)
            flat = ytdlp.FlatPlaylist(title, [ytdlp.FlatEntry(1, info["id"], title)])
        else:
            flat = flat or ytdlp.resolve_flat(release.source_url, args.cookies, args.verbose)
            artist = args.artist or release.artist or infer_flat_artist(flat) or "Unknown Artist"
            album = args.album or release.title or clean_playlist_title(
                flat.title or "Unknown Album"
            )
            year = release.year
            cover_url = release.cover_url or best_thumbnail(flat.thumbnails)

        directory = args.library / sanitize_component(artist) / sanitize_component(album)
        print(f"{progress} {artist} — {album} ({len(flat.entries)} track(s))")
        existing = scan_existing_ids(directory)
        kept = set() if args.force else {e.id for e in flat.entries if e.id in existing}
        skipped = sum(entry.id in kept for entry in flat.entries)

        if args.dry_run:
            for entry in flat.entries:
                state = "existing" if entry.id in kept else "download"
                print(f"  [{state}] {entry.index:02}. {entry.title or entry.id} ({entry.id})")
            return Summary(skipped=skipped)

        directory.mkdir(parents=True, exist_ok=True)
        cover_path = directory / "cover.jpg"
        self.save_cover(cover_url, cover_path)
        missing = [entry for entry in flat.entries if entry.id not in kept]
        if not missing:
            print(f"  up to date ({skipped} existing track(s))")
            return Summary(skipped=skipped)

        staging = args.library / f".ymd-resume-{fnv1a64(release.dedupe_key.encode()):016x}"
        if args.force:
            shutil.rmtree(staging, ignore_errors=True)
        staging.mkdir(parents=True, exist_ok=True)
        tracks, stderr = self.fetch_tracks(release, flat, missing, staging)
        if not tracks:
            raise YmdError(
                f"yt-dlp downloaded no usable audio for {release.label}{stderr_hint(stderr)}"
            )
        self.save_cover(next(filter(None, (info_cover_url(t.info) for t in tracks)), None), cover_path)

        target = Target(
            artist, album, year, directory, existing,
            track_total=flat.total_tracks,
            multi_disc=any((t.info.get("disc_number") or 1) > 1 for t in tracks),
            cover=cover_path.read_bytes() if cover_path.is_file() else None,
        )
        stats = Summary(skipped=skipped)
        numbers = {entry.id: entry.index for entry in flat.entries}
        for track in tracks:
            number = numbers[track.id]
            title = track.info.get("title") or track.id
            try:
                provider = self.finalize_track(target, track, number)
            except (YmdError, OSError) as error:
                stats.failed += 1
                print(f"  ✗ {number:02}. {title}: {error}", file=sys.stderr)
                continue
            stats.downloaded += 1
            stats.lyrics += provider is not None
            stats.without_lyrics += provider is None
            print(f"  ✓ {number:02}. {title} [{provider or 'no lyrics'}]")

        absent = len({entry.id for entry in missing}) - len(tracks)
        if absent > 0:
            stats.failed += absent
            print(f"  warning: {absent} requested track(s) were not downloaded{stderr_hint(stderr)}",
                  file=sys.stderr)
        if not stats.failed:
            shutil.rmtree(staging, ignore_errors=True)
        print(
            f"  downloaded {stats.downloaded}, skipped {stats.skipped}, lyrics {stats.lyrics}, "
            f"missing lyrics {stats.without_lyrics}, failed {stats.failed}"
        )
        return stats

    def fetch_tracks(self, release, flat, missing, staging):
        """Downloads whatever is not staged yet; returns (staged tracks, stderr)."""
        args = self.args
        wanted = {entry.id for entry in missing}
        staged = {track.id for track in ytdlp.usable_staged_tracks(staging, wanted)}
        needed = [entry for entry in missing if entry.id not in staged]
        stderr = ""
        if needed:
            urls, options = [release.source_url], {}
            if release.direct_video:
                options["no_playlist"] = True
            elif flat.nested:
                urls = [e.url or f"https://www.youtube.com/watch?v={e.id}" for e in needed]
                options["no_playlist"] = True
            elif len(needed) < len(flat.entries):
                options["playlist_items"] = [entry.index for entry in needed]
            stderr = ytdlp.download(
                urls, staging, args.cookies, args.format, args.verbose, **options
            )
        return ytdlp.usable_staged_tracks(staging, wanted), stderr

    def save_cover(self, url, path):
        if not url or path.is_file():
            return
        try:
            download_cover(url, path)
            print("  cover.jpg saved")
        except (YmdError, OSError) as error:
            if self.args.verbose:
                print(f"  cover warning: {error}", file=sys.stderr)

    # --- tracks ------------------------------------------------------------

    def finalize_track(self, target, track, number):
        """Tags a staged track and moves it into the library. Returns the lyrics
        provider, or None without lyrics."""
        info = track.info
        title = (info.get("title") or "").strip() or track.id
        artist = track_artist_from_info(info, target.artist)
        disc = info.get("disc_number") or 1
        prepared = prepare_audio_file(track.path, info.get("acodec"))

        directory = target.directory / f"Disc {disc}" if target.multi_disc else target.directory
        name = f"{number:02} - {sanitize_component(title)}"
        destination = directory / f"{name}{prepared.suffix}"
        if destination.is_file() and read_existing_id(destination) not in (None, track.id):
            destination = directory / f"{name} [{track.id}]{prepared.suffix}"

        text = provider = None
        if not self.args.no_lyrics:
            duration = info.get("duration")
            query = lyrics.LyricsQuery(
                track.id, title, artist, target.album,
                int(duration + 0.5) if duration is not None else None,
            )
            if result := lyrics.lookup(query, self.args.lyrics_order, self.args.verbose):
                text, provider = lyrics.format_lrc(query, result), result.provider

        instrumental = lyrics.is_instrumental_title(title)
        write_tags(
            prepared,
            title=title,
            artist=artist,
            album_artist=target.artist,
            album=target.album,
            track=(number, target.track_total),
            disc=(disc, None if target.multi_disc else 1),
            date=format_release_date(
                info.get("release_date") or info.get("upload_date"),
                info.get("release_year") or target.year,
            ),
            comment=f"https://music.youtube.com/watch?v={track.id}",
            lyrics=text,
            clear_lyrics=instrumental,
            cover=target.cover,
        )
        move_file(prepared, destination)
        track.remove()
        self.files[track.id] = destination

        sidecar = destination.with_suffix(".lrc")
        old = target.existing.get(track.id)
        if old and old != destination:
            old.unlink(missing_ok=True)
            old.with_suffix(".lrc").unlink(missing_ok=True)
        if text:
            sidecar.write_text(text, encoding="utf-8")
        elif instrumental:
            sidecar.unlink(missing_ok=True)
        return provider


def playlist_release(playlist_id):
    return Release(
        f"https://music.youtube.com/playlist?list={playlist_id}", f"playlist:{playlist_id}"
    )


def video_release(video_id):
    return Release(
        f"https://music.youtube.com/watch?v={video_id}", f"video:{video_id}", direct_video=True
    )


def release_type_allowed(release_type, allowed):
    value = (release_type or "other").lower()
    return not allowed or (value if value in ("single", "album", "ep") else "other") in allowed


def fnv1a64(data):
    """Names the staging directory; must stay stable so downloads can resume."""
    value = 0xCBF29CE484222325
    for byte in data:
        value = (value ^ byte) * 0x100000001B3 & 0xFFFFFFFFFFFFFFFF
    return value


def collect_urls(args):
    urls = [url.strip() for url in args.urls]
    if args.from_file:
        lines = args.from_file.read_text(encoding="utf-8").splitlines()
        urls += [line.strip() for line in lines if not line.strip().startswith("#")]
    return [url for url in urls if url]


def require_terminal():
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        raise YmdError("interactive selection failed (-i needs a terminal)")


def pick_releases(releases):
    require_terminal()
    import questionary

    choices = [
        questionary.Choice(f"{r.release_type or '-':<7} {r.year or '':<4}  {r.label}", value=index)
        for index, r in enumerate(releases)
    ]
    picked = questionary.checkbox(
        "Download which?",
        choices=choices,
        use_search_filter=True,
        use_jk_keys=False,
        instruction="(↑↓ move, space toggle, type to search, ctrl-a all, enter download, ctrl-c cancel)",
    ).ask()
    return [releases[index] for index in sorted(picked or [])]


def pick_tracks(choices):
    """Lets the user switch each choice between its options, starting at its id.
    Returns the picked ids, None for the ones to skip."""
    require_terminal()
    from prompt_toolkit import Application
    from prompt_toolkit.key_binding import KeyBindings
    from prompt_toolkit.layout import FormattedTextControl, Layout, ScrollOffsets, Window

    ids = [[track and track.id for _, track in choice.options] for choice in choices]
    # A dead upload cannot be offered, so its id may not be among the options: skip it.
    selected = [
        row.index(choice.id) if choice.id in row else len(row) - 1
        for row, choice in zip(ids, choices)
    ]
    current = 0

    def render():
        text = [("bold", "Download what? "),
                ("", "(↑↓ track, ←→ change, enter download, ctrl-c cancel)\n")]
        for index, choice in enumerate(choices):
            title = choice.entry.title or choice.entry.id
            if index != current:
                label, track = choice.options[selected[index]]
                text.append(("", f"  {title}  → {label}{f': {track}' if track else ''}\n"))
                continue
            text.append(("bold", f"❯ {title}\n"))
            for option, (label, track) in enumerate(choice.options):
                active = option == selected[index]
                if active:
                    text.append(("[SetCursorPosition]", ""))
                line = f"    {'●' if active else '○'} {label:<13} {track or ''}".rstrip()
                text.append(("bold" if active else "", f"{line}\n"))
        return text

    keys = KeyBindings()

    @keys.add("up")
    @keys.add("down")
    def _(event):
        nonlocal current
        step = -1 if event.key_sequence[0].key == "up" else 1
        current = (current + step) % len(choices)

    @keys.add("left")
    @keys.add("right")
    def _(event):
        step = -1 if event.key_sequence[0].key == "left" else 1
        selected[current] = (selected[current] + step) % len(ids[current])

    @keys.add("enter")
    def _(event):
        event.app.exit()

    @keys.add("c-c")
    def _(event):
        event.app.exit(exception=KeyboardInterrupt)

    window = Window(
        FormattedTextControl(render, focusable=True, show_cursor=False),
        scroll_offsets=ScrollOffsets(top=8, bottom=8),
    )
    Application(Layout(window), key_bindings=keys).run()
    return [row[option] for row, option in zip(ids, selected)]


def infer_flat_artist(flat):
    names = Counter(
        strip_topic(name)
        for entry in flat.entries
        for name in (entry.channel, entry.uploader)
        if name and name.strip()
    )
    return names.most_common(1)[0][0] if names else flat.channel or flat.uploader


def stderr_hint(stderr):
    tail = "\n".join(stderr.strip().splitlines()[-3:])
    return f":\n  {tail}" if tail else ""


def query_parameter(url, key):
    match = re.search(rf"[?&]{re.escape(key)}=([^&]+)", url)
    return match[1] if match else None


def path_after(url, marker):
    _, found, rest = url.partition(marker)
    return re.split(r"[?/#&]", rest)[0] or None if found else None


def youtube_handle(url):
    match = re.match(r"[^/]*://(?:[^/]*\.)?youtube\.com/@([^/?#]+)/*(?:[?#]|$)", url)
    return match[1] if match else None
