# ymd

`ymd` downloads YouTube Music songs, albums, playlists, and an artist's
discography into an on-disk music library, with tags, embedded covers, sidecar
covers, and lyrics.

## What it writes

For every release, `ymd` creates:

```text
<library>/<Artist>/<Release>/
  01 - Track Title.opus
  01 - Track Title.lrc
  cover.jpg
```

- Audio is YouTube's Opus stream remuxed losslessly into Ogg Opus (`.opus`).
  With `--format m4a`, or if only an AAC stream is available, the file is `.m4a`.
- Tags: title, track artist, album artist, album, track/disc numbers, date,
  YouTube URL, embedded front cover, and `LYRICS` (Vorbis comment).
- `cover.jpg` is a 1200×1200 JPEG saved both in the folder and embedded in
  each track.
- Lyrics are written as an `.lrc` sidecar (same basename as the audio) and
  embedded in the audio tag. Synced LRC is preferred over plain lyrics.

## Lyrics providers

Lyrics are fetched in priority order, inspired by
[better-lyrics](https://github.com/better-lyrics/better-lyrics):

1. **Unison** (`unison.betterlyrics.org`) — keyed by the exact YouTube video
   id; supports TTML, LRC, and plain lyrics. TTML is converted to line-synced
   LRC.
2. **LRCLIB** (`lrclib.net`) — exact and search lookups, preferring synced
   lyrics, matching duration, and original-script lyrics over romanizations.
3. **YouTube Music** — the lyrics supplied by YouTube Music (unsynced), via
   [ytmusicapi](https://github.com/sigma67/ytmusicapi).

Any synced source wins over unsynced lyrics. Change the order with
`--lyrics-order`, or disable lyrics with `--no-lyrics`.

## Install

```sh
cd ~/git/ymd
uv tool install .
```

This installs yt-dlp along with `ymd`. `ffmpeg` must be in `PATH`. When YouTube
changes something and `ymd` breaks, `uv tool upgrade ymd` updates yt-dlp and
ytmusicapi.

yt-dlp runs inside `ymd` and still reads your yt-dlp configuration file.

## Usage

```sh
# Albums, singles, playlists, artist discography pages, or watch URLs
ymd download https://music.youtube.com/playlist?list=OLAK5uy_... -o ~/Music

# Read a URL list (# comments and blank lines are ignored)
ymd download --from-file albums.txt -o /srv/plex/audio --cookies ~/cookies.txt

# Process several releases in parallel, preview first
ymd download --from-file albums.txt -o /srv/plex/audio --dry-run
ymd download --from-file albums.txt -o /srv/plex/audio --jobs 3

# Only expand singles from an artist discography page
ymd download --release-types single 'https://music.youtube.com/browse/MPADUC...' -o ~/Music

# Pick releases from a checkbox list (space toggles, type to search); --release-types narrows the list
ymd download -i 'https://music.youtube.com/@c418' -o ~/Music
ymd download -i --release-types album,ep 'https://music.youtube.com/@c418' -o ~/Music

# Choose between song, upload and skip for each video in a playlist
ymd download -i 'https://music.youtube.com/playlist?list=PL...' -o ~/Music

# Add or refresh lyrics for files already in the library
ymd lyrics ~/Music/Ado

# Fetch lyrics without writing sidecars or embedding tags
ymd lyrics ~/Music/Ado --no-sidecar
ymd lyrics ~/Music/Ado --no-embed
ymd lyrics ~/Music/Ado --force
```

Re-running a download skips tracks already present in the release folder
(matched by the YouTube video id stored in the `COMMENT` tag). If a download is
interrupted, re-running the same command resumes from the staging directory and
only downloads the tracks that are still missing. Use `--force` to redownload
and retag, and `--no-lyrics` to skip lyrics.

If a cookies file is supplied but yt-dlp reports the session as invalid or
rate-limited, `ymd` automatically retries without cookies. Instrumental tracks
(titles containing Instrumental / Off Vocal / Karaoke) are left without lyrics,
and `ymd lyrics` cleans any stale lyric files from them.

## Songs, videos and playlists

`ymd` downloads songs, not videos. A video link or playlist entry (music video,
fan upload, or dead id) is swapped for the Songs result with the same title and
artist; a live video or remix is not swapped for the studio song. In a playlist,
an entry with no such song is reported and skipped; a direct video link is
downloaded as it is.

`--source upload` (or `YMD_SOURCE=upload`) downloads exactly the listed videos
instead. With `-i`, you choose for each video: ←→ switches between the song (or
the top Songs results when none matches), the upload, and skip.

User playlists (anything that is not an album's `OLAK5uy_...` list) are filed
track by track, under each track's own `<Artist>/<Album>/`, and listed in
`<library>/Playlists/<name>.m3u8` (playlist order, relative paths; unavailable
tracks are noted as comments). Tracks already anywhere in the library are not
downloaded again. Choices made with `-i` are recorded in that file and reused by
later runs, whatever `--source` says; run with `-i` again to change them. Pass
`--album` to keep a playlist together in one folder, without an `.m3u8`.

Supported inputs include:

- `music.youtube.com/playlist?list=...` (YouTube Music albums and playlists)
- `music.youtube.com/watch?v=...` (single songs)
- `music.youtube.com/browse/MPREb_...` (album pages)
- `music.youtube.com/browse/MPAD...` or `/channel/UC...` (artist discographies;
  use `--release-types single,album` to filter)

## Shell completions

`ymd` generates completions for bash, zsh, fish, elvish, PowerShell, and
nushell. All subcommands, options, and enum values are included; file and
directory options use the shell's own filesystem completion. The scripts are
static: pressing Tab never starts `ymd`, so re-run `install-completions` after
updating to a version with new options.

```sh
# Print a completion script
ymd completions zsh > _ymd

# Or install it in the standard per-user location for your shell
ymd install-completions --shell zsh
```

For zsh, make sure the containing directory is in `fpath` before `compinit`
(for example `fpath=(~/.local/share/zsh/site-functions $fpath)`).

## Development

```sh
uv sync
uv run pytest
uv run ymd --help
```
