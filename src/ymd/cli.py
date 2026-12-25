"""Command line definition.

Only the standard library is imported here; each command loads what it needs, so
`ymd --help` and argument errors stay fast.
"""

import argparse
import os
import sys
from pathlib import Path

from ymd import YmdError, __version__

FORMATS = {
    "opus": "Ogg Opus, remuxed losslessly from YouTube's Opus stream",
    "m4a": "AAC/M4A, selected when YouTube offers an AAC stream",
}
LYRICS_PROVIDERS = ("unison", "lrclib", "ytmusic")
SOURCES = ("song", "upload")
RELEASE_TYPES = ("single", "album", "ep", "other")
SHELLS = ("bash", "zsh", "fish", "elvish", "powershell", "nushell")

EPILOG = """\
Examples:
  ymd download https://music.youtube.com/playlist?list=OLAK5uy_... -o ~/Music
  ymd download --from-file albums.txt -o /srv/plex/audio --cookies cookies.txt
  ymd lyrics ~/Music/Ado --lyrics-order unison,lrclib
  ymd completions zsh > _ymd"""


class CommaChoices(tuple):
    """Choices for a comma-separated option: help and completions see each value,
    validation accepts a list of them."""

    def __contains__(self, value):
        if isinstance(value, list):
            return all(tuple.__contains__(self, item) for item in value)
        return tuple.__contains__(self, value)


def comma_list(choices):
    def parse(text):
        values = text.split(",")
        for value in values:
            if value not in choices:
                raise argparse.ArgumentTypeError(
                    f"invalid value {value!r} (choose from {', '.join(choices)})"
                )
        return values

    return parse


def job_count(text):
    try:
        value = int(text)
    except ValueError:
        value = 0
    if not 1 <= value <= 16:
        raise argparse.ArgumentTypeError(f"{text!r} is not in 1..16")
    return value


class ExtendOverDefault(argparse.Action):
    """Like "extend", but the first use replaces the default."""

    def __call__(self, parser, namespace, values, option_string=None):
        current = getattr(namespace, self.dest)
        base = [] if current is self.default else current
        setattr(namespace, self.dest, [*base, *values])


def add_lyrics_order(parser):
    parser.add_argument(
        "--lyrics-order",
        action=ExtendOverDefault,
        type=comma_list(LYRICS_PROVIDERS),
        choices=CommaChoices(LYRICS_PROVIDERS),
        default=list(LYRICS_PROVIDERS),
        metavar="PROVIDERS",
        help="Lyrics provider priority order, comma separated (default: unison,lrclib,ytmusic)",
    )


def build_parser():
    # The completion generators use the FILE, DIR and PATH metavars to pick
    # filesystem completion.
    parser = argparse.ArgumentParser(
        prog="ymd",
        description="Download YouTube Music songs into a music library with metadata, artwork and lyrics",
        epilog=EPILOG,
        formatter_class=argparse.RawDescriptionHelpFormatter,
        allow_abbrev=False,
    )
    parser.add_argument("-V", "--version", action="version", version=f"ymd {__version__}")
    commands = parser.add_subparsers(dest="command", metavar="COMMAND", required=True)

    def command(name, summary):
        return commands.add_parser(name, help=summary, description=summary, allow_abbrev=False)

    p = command("download", "Download songs, albums, playlists or an artist's discography")
    p.add_argument("urls", nargs="*", metavar="URL",
                   help="YouTube Music URLs (songs, albums, playlists, artist discographies)")
    p.add_argument("-f", "--from-file", type=Path, metavar="FILE",
                   help="Read URLs from a file (one per line; blank lines and # comments ignored)")
    p.add_argument("-o", "--library", type=Path, metavar="DIR",
                   default=Path(os.environ.get("YMD_LIBRARY") or "."),
                   help="Music library root; files are placed in <LIBRARY>/<Artist>/<Release>/ "
                        "(env: YMD_LIBRARY, default: current directory)")
    p.add_argument("--artist", metavar="NAME", help="Override the release artist (and artist folder)")
    p.add_argument("--album", metavar="NAME", help="Override the release title (and album folder)")
    p.add_argument("--cookies", type=Path, metavar="FILE",
                   default=Path(os.environ["YMD_COOKIES"]) if os.environ.get("YMD_COOKIES") else None,
                   help="Netscape cookies file passed to yt-dlp (env: YMD_COOKIES)")
    p.add_argument("--format", choices=tuple(FORMATS), default="opus",
                   help="Preferred audio format (default: opus, remuxed losslessly from YouTube's Opus stream)")
    p.add_argument("--source", choices=SOURCES, default=os.environ.get("YMD_SOURCE") or "song",
                   help="For video links and user playlists: download the matching song, or the "
                        "upload exactly as listed (env: YMD_SOURCE, default: song)")
    p.add_argument("--release-types", action=ExtendOverDefault, type=comma_list(RELEASE_TYPES),
                   choices=CommaChoices(RELEASE_TYPES), default=[], metavar="TYPE",
                   help="Only expand releases of these types from artist discography pages "
                        "(comma separated: single, album, ep, other)")
    p.add_argument("-i", "--interactive", action="store_true",
                   help="Choose which releases to download from a searchable checkbox list, and "
                        "song, upload or skip for each video in a user playlist")
    add_lyrics_order(p)
    p.add_argument("--no-lyrics", action="store_true", help="Do not fetch lyrics")
    p.add_argument("--force", action="store_true", help="Redownload and retag existing tracks")
    p.add_argument("--dry-run", action="store_true",
                   help="Show what would be downloaded without changing anything")
    p.add_argument("-j", "--jobs", type=job_count, default=1, metavar="JOBS",
                   help="Number of releases to process concurrently (1-16, default: 1)")
    p.add_argument("-v", "--verbose", action="store_true", help="Show yt-dlp and provider output")

    p = command("lyrics", "Add or refresh lyrics for audio files already in the library")
    p.add_argument("paths", nargs="+", type=Path, metavar="PATH",
                   help="Audio files or directories to walk recursively")
    add_lyrics_order(p)
    p.add_argument("--force", action="store_true",
                   help="Refetch lyrics even when a .lrc sidecar already exists")
    p.add_argument("--no-embed", action="store_true", help="Do not embed lyrics into the audio tags")
    p.add_argument("--no-sidecar", action="store_true", help="Do not write .lrc sidecar files")
    p.add_argument("--dry-run", action="store_true",
                   help="Show what would be fetched without changing anything")
    p.add_argument("-v", "--verbose", action="store_true", help="Show provider output")

    p = command("completions", "Print a shell completion script")
    p.add_argument("shell", choices=SHELLS, help="Shell to generate completions for")
    p.add_argument("-o", "--output", type=Path, metavar="FILE",
                   help="Write the script to a file instead of stdout")

    p = command("install-completions",
                "Install a completion script in the standard user directory for a shell")
    p.add_argument("--shell", choices=SHELLS, help="Shell to install for (defaults to $SHELL)")
    p.add_argument("--dir", type=Path, metavar="DIR",
                   help="Destination directory (defaults to the standard user completion directory)")
    return parser


def parse_args(argv=None):
    parser = build_parser()
    args, extra = parser.parse_known_args(argv)
    # argparse gives a positional list only its first run of values, so
    # "URL1 -o DIR URL2" leaves URL2 over.
    if extra and not any(value.startswith("-") for value in extra):
        if args.command == "download":
            args.urls += extra
            extra = []
        elif args.command == "lyrics":
            args.paths += map(Path, extra)
            extra = []
    if extra:
        parser.error(f"unrecognized arguments: {' '.join(extra)}")
    if args.command == "download" and args.source not in SOURCES:  # argparse trusts defaults
        parser.error(f"invalid YMD_SOURCE: {args.source!r} (choose from {', '.join(SOURCES)})")
    return args


def run(args):
    if args.command == "download":
        from ymd.download import Downloader

        Downloader(args).run()
    elif args.command == "lyrics":
        from ymd import lyrics_cmd

        lyrics_cmd.run(args)
    else:
        from ymd import completions

        if args.command == "completions":
            completions.write(args)
        else:
            completions.install(args)


def main():
    if len(sys.argv) == 1:
        build_parser().print_help(sys.stderr)
        sys.exit(2)
    args = parse_args()
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(line_buffering=True)
    try:
        run(args)
    except KeyboardInterrupt:
        print("interrupted", file=sys.stderr)
        sys.stderr.flush()
        # Worker threads may still be inside yt-dlp; do not wait for them.
        os._exit(130)
    except (YmdError, OSError) as error:
        print(f"error: {error}", file=sys.stderr)
        sys.exit(1)
