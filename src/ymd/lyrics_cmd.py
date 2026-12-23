"""The `ymd lyrics` command."""

import sys

from ymd import YmdError, lyrics
from ymd.media import (
    is_library_audio_file, read_audio_meta, remove_lyrics_tag, walk_audio_files, write_lyrics_tag,
)


def run(args):
    files = collect_audio_files(args.paths)
    if not files:
        raise YmdError("no supported audio files were found")
    counts = {"found": 0, "missing": 0, "skipped": 0, "failed": 0}
    print(f"Looking up lyrics for {len(files)} file(s).")
    for file in files:
        try:
            outcome = _process(file, args)
        except YmdError as error:
            outcome = "failed"
            print(f"  {file}: {error}", file=sys.stderr)
        if outcome:
            counts[outcome] += 1
    print("\nDone: {found} found, {missing} not found, {skipped} skipped, {failed} failed."
          .format(**counts))
    if counts["failed"]:
        raise YmdError(f"completed with {counts['failed']} failure(s)")


def _process(file, args):
    sidecar = file.with_suffix(".lrc")
    meta = read_audio_meta(file)
    label = f"{meta.artist} — {meta.title}"
    if lyrics.is_instrumental_title(meta.title):
        if not args.dry_run:
            sidecar.unlink(missing_ok=True)
            if not args.no_embed:
                remove_lyrics_tag(file)
        print(f"  - {label} (instrumental)")
        return "skipped"
    if sidecar.is_file() and not args.force:
        if args.verbose:
            print(f"  skip {file} (existing .lrc)")
        return "skipped"
    if args.dry_run:
        print(f"  {label} — {file}" + (f" (video {meta.video_id})" if meta.video_id else ""))
        return None
    query = lyrics.LyricsQuery(meta.video_id, meta.title, meta.artist, meta.album, meta.duration)
    result = lyrics.lookup(query, args.lyrics_order, args.verbose)
    if result is None:
        print(f"  ✗ {label}")
        return "missing"
    text = lyrics.format_lrc(query, result)
    if not args.no_sidecar:
        sidecar.write_text(text, encoding="utf-8")
    if not args.no_embed:
        write_lyrics_tag(file, text)
    print(f"  ✓ {label} [{result.provider}]")
    return "found"


def collect_audio_files(paths):
    files = set()
    for path in paths:
        if path.is_file():
            if not is_library_audio_file(path):
                raise YmdError(f"not a supported audio file: {path}")
            files.add(path)
        elif path.is_dir():
            files.update(walk_audio_files(path))
        else:
            raise YmdError(f"path does not exist: {path}")
    return sorted(files)
