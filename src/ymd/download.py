"""The `ymd download` command."""

import re
import shutil
import sys
import traceback
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, fields

from ymd import YmdError, innertube, lyrics, ytdlp
from ymd.media import (
    best_thumbnail, download_cover, extract_video_id, format_release_date, info_cover_url,
    move_file, prepare_audio_file, read_existing_id, release_artist_from_info, sanitize_component,
    scan_existing_ids, strip_topic, track_artist_from_info, write_tags,
)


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
        if args.interactive:
            releases = pick_releases(releases)
            if not releases:
                print("Nothing selected.")
                return
        print(f"Resolved {len(releases)} unique release(s) from {len(urls)} input URL(s).")

        def job(numbered):
            position, release = numbered
            progress = f"[{position}/{len(releases)}]"
            try:
                return self.process_release(release, progress)
            except Exception as error:  # one bad release must not stop the others
                print(f"{progress} failed: {release.label}\n  {error}", file=sys.stderr)
                if args.verbose and not isinstance(error, YmdError):
                    traceback.print_exc()
                return Summary(failed=1)

        summary = Summary()
        if args.jobs == 1 or len(releases) == 1:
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
            return self.discography_releases(innertube.channel_id_from_handle(handle))
        if playlist_id := query_parameter(url, "list"):
            return [playlist_release(playlist_id)]
        if video_id := extract_video_id(url):
            return [Release(url, f"video:{video_id}", direct_video=True)]
        if browse_id := path_after(url, "/browse/"):
            return [Release(url, f"browse:{browse_id}")]
        if url.startswith(("http://", "https://")):
            return [Release(url, f"url:{url}")]
        raise YmdError(f"unsupported URL: {url}")

    def discography_releases(self, channel_id):
        # Artists with few releases get no "More" link to this page, but it exists anyway.
        artist, items = innertube.discography(f"MPAD{channel_id}")
        releases = []
        for item in items:
            if not release_type_allowed(item.release_type, self.args.release_types):
                continue
            if item.playlist_id:
                release = playlist_release(item.playlist_id)
            elif item.browse_id:
                release = Release(
                    f"https://music.youtube.com/browse/{item.browse_id}", f"browse:{item.browse_id}"
                )
            else:
                continue
            release.title, release.artist, release.year = item.title, artist, item.year
            release.release_type, release.cover_url = item.release_type, item.cover_url
            releases.append(release)
        return releases

    # --- releases ----------------------------------------------------------

    def process_release(self, release, progress):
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
            flat = ytdlp.resolve_flat(release.source_url, args.cookies, args.verbose)
            artist = args.artist or release.artist or infer_flat_artist(flat) or "Unknown Artist"
            album = args.album or release.title or innertube.clean_playlist_title(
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


def pick_releases(releases):
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        raise YmdError("interactive selection failed (-i needs a terminal)")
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
